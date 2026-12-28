mod json_rpc;
mod mcp;
mod paths;
mod pcm;
mod web_worker_cli;

use json_rpc::{
    json_get_bool, json_get_i64, json_get_str, parse_json_object, tcp_json_line, tcp_json_line_ex,
    RpcOutcome,
};
use paths::{
    absolutize_caller_path_args, decode_text_auto_bom_lf, read_text_utf8_strip_bom_lf,
    resolve_existing_path, resolve_runtime_db_path,
};
use qqbot_core::config::read_text_utf8_strip_bom;
use qqbot_core::{doctor, find_python_executable_in_bases, sha256_hex};
use serde_json::{json, Map, Value};
use std::env;
use std::fs;
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{self, Command};

const HELP_SNAPSHOT: &str = include_str!("help_snapshot.json");
const SCHEMA_SNAPSHOT: &str = include_str!("schema_snapshot.json");

fn write_stdout_line(line: &str) {
    let stdout = io::stdout();
    let mut handle = stdout.lock();
    let _ = handle.write_all(line.as_bytes());
    let _ = handle.write_all(b"\n");
    let _ = handle.flush();
}

fn extract_option_value(args: &[String], flag: &str) -> Option<String> {
    let prefix = format!("{flag}=");
    let mut idx = 0;
    while idx < args.len() {
        let cur = &args[idx];
        if cur == flag {
            return args.get(idx + 1).cloned();
        }
        if let Some(rest) = cur.strip_prefix(&prefix) {
            return Some(rest.to_string());
        }
        idx += 1;
    }
    None
}

pub(crate) fn discover_active_webchat_accounts(
    db_dir: &Path,
    prefix: &str,
) -> Vec<(String, String, u16)> {
    let mut active: Vec<(String, String, u16)> = Vec::new();
    if let Ok(entries) = fs::read_dir(db_dir) {
        for entry in entries.flatten() {
            let fname = entry.file_name().to_string_lossy().to_string();
            if !fname.starts_with(prefix) || !fname.ends_with(".json") {
                continue;
            }
            if let Ok(content) = read_text_utf8_strip_bom(&entry.path()) {
                let ns = match json_get_str(&content, "namespace") {
                    Some(v) if !v.is_empty() => v,
                    _ => continue,
                };
                let token = match json_get_str(&content, "token") {
                    Some(v) if !v.is_empty() => v,
                    _ => continue,
                };
                let port = match json_get_i64(&content, "port") {
                    Some(v) if v > 0 && v <= 65535 => v as u16,
                    _ => continue,
                };
                let req = json!({
                    "token": token,
                    "operation": "ping",
                    "params": {}
                })
                .to_string();
                if let Some(resp) = tcp_json_line(port, &req) {
                    if json_get_bool(&resp, "ok") == Some(true) {
                        active.push((ns, token, port));
                    }
                }
            }
        }
    }
    active.sort_by(|a, b| a.0.cmp(&b.0));
    active
}

fn try_webchat_fastpath(args: &[String], home: &Path, orig_cwd: &Path) -> Option<i32> {
    if args.is_empty() {
        return None;
    }
    let op = args[0].as_str();
    let valid_ops = [
        "accounts",
        "list",
        "prepare",
        "confirm",
        "submit-reply",
        "status",
        "cancel",
        "reset",
        "pause",
        "resume",
        "rebind",
        "bind-url",
        "list-urls",
        "bind-channel-url",
        "reinject-preset",
        "unbind-scope",
        "switch-account",
        "reset-skill-reminders",
        "ping",
        "health",
    ];
    if !valid_ops.contains(&op) {
        return None;
    }
    let rest = &args[1..];
    // Strict flag validation: delegate any unknown, malformed, conflicting, or Python-only flag to Python argparse.
    const VALUE_FLAGS: [&str; 14] = [
        "--namespace",
        "--config",
        "--turn-id",
        "--conversation-url",
        "--account-alias",
        "--profile-alias",
        "--google-account",
        "--mode",
        "--reason",
        "--scope",
        "--channel",
        "--title",
        "--text",
        "--text-file",
    ];
    let mut text_sources = 0usize;
    let mut vi = 0usize;
    while vi < rest.len() {
        let token = rest[vi].as_str();
        if token == "--stdin" {
            text_sources += 1;
            vi += 1;
            continue;
        }
        if let Some((flag, _val)) = token.split_once('=') {
            if VALUE_FLAGS.contains(&flag) {
                if flag == "--text" || flag == "--text-file" {
                    text_sources += 1;
                }
                vi += 1;
                continue;
            }
            return None;
        }
        if VALUE_FLAGS.contains(&token) {
            if vi + 1 >= rest.len() {
                return None;
            }
            if token == "--text" || token == "--text-file" {
                text_sources += 1;
            }
            vi += 2;
            continue;
        }
        return None;
    }
    if text_sources > 1 {
        return None;
    }
    let cfg_override = extract_option_value(rest, "--config");
    if let Some(ref cfg) = cfg_override {
        let cfg_resolved = resolve_existing_path(cfg, orig_cwd, Some(home)).0;
        if !cfg_resolved.is_file() {
            return None;
        }
    }
    let db_path = resolve_runtime_db_path(home, cfg_override.as_deref(), orig_cwd);
    let db_dir = db_path.parent()?;
    let db_name = db_path.file_name()?.to_string_lossy();
    let prefix = format!("{db_name}.webchat-");

    if op == "accounts" {
        let accounts: Vec<String> = discover_active_webchat_accounts(db_dir, &prefix)
            .into_iter()
            .map(|(ns, _, _)| ns)
            .collect();
        let line = json!({ "ok": true, "accounts": accounts }).to_string();
        write_stdout_line(&line);
        return Some(0);
    }

    let namespace = extract_option_value(rest, "--namespace").unwrap_or_default();
    let (token, port) = if namespace.is_empty() {
        let active = discover_active_webchat_accounts(db_dir, &prefix);
        match active.len() {
            0 => {
                write_stdout_line("{\"ok\":false,\"error\":\"runtime_unavailable\"}");
                return Some(1);
            }
            1 => (active[0].1.clone(), active[0].2),
            _ => {
                write_stdout_line("{\"ok\":false,\"error\":\"namespace_required\"}");
                return Some(1);
            }
        }
    } else {
        let digest = &sha256_hex(namespace.as_bytes())[..24];
        let sidecar = db_dir.join(format!("{db_name}.webchat-{digest}.json"));
        let content = match read_text_utf8_strip_bom(&sidecar) {
            Ok(c) => c,
            Err(_) => {
                write_stdout_line("{\"ok\":false,\"error\":\"runtime_unavailable\"}");
                return Some(1);
            }
        };
        let entry_ns = json_get_str(&content, "namespace").unwrap_or_default();
        let tok = match json_get_str(&content, "token") {
            Some(t) if entry_ns == namespace => t,
            _ => {
                write_stdout_line("{\"ok\":false,\"error\":\"runtime_unavailable\"}");
                return Some(1);
            }
        };
        let prt = match json_get_i64(&content, "port") {
            Some(v) if v > 0 && v <= 65535 => v as u16,
            _ => {
                write_stdout_line("{\"ok\":false,\"error\":\"runtime_unavailable\"}");
                return Some(1);
            }
        };
        (tok, prt)
    };

    let mut params = Map::new();
    for (flag, key) in [
        ("--turn-id", "turn_id"),
        ("--conversation-url", "conversation_url"),
        ("--account-alias", "account_alias"),
        ("--profile-alias", "profile_alias"),
        ("--google-account", "google_account"),
        ("--mode", "mode"),
        ("--reason", "reason"),
        ("--scope", "scope"),
        ("--channel", "channel"),
        ("--title", "title"),
    ] {
        if let Some(val) = extract_option_value(rest, flag) {
            if !val.is_empty() {
                params.insert(key.to_string(), Value::String(val));
            }
        }
    }
    if let Some(inline_text) = extract_option_value(rest, "--text") {
        params.insert("text".to_string(), Value::String(inline_text));
    } else if let Some(text_file) = extract_option_value(rest, "--text-file") {
        let resolved_tf = resolve_existing_path(&text_file, orig_cwd, Some(home)).0;
        match read_text_utf8_strip_bom_lf(&resolved_tf) {
            Ok(txt) => {
                params.insert("text".to_string(), Value::String(txt));
            }
            Err(err) => {
                let line = json!({ "ok": false, "error": err.to_string() }).to_string();
                write_stdout_line(&line);
                return Some(1);
            }
        }
    } else if rest.iter().any(|a| a == "--stdin") {
        let mut buf = Vec::new();
        if io::stdin().read_to_end(&mut buf).is_ok() {
            let cleaned = decode_text_auto_bom_lf(&buf);
            params.insert("text".to_string(), Value::String(cleaned));
        }
    }
    let req = json!({
        "token": token,
        "operation": op,
        "params": params,
    })
    .to_string();
    match tcp_json_line(port, &req) {
        Some(resp) => {
            write_stdout_line(&resp);
            let ok = json_get_bool(&resp, "ok").unwrap_or(false);
            Some(if ok { 0 } else { 1 })
        }
        None => {
            write_stdout_line("{\"ok\":false,\"error\":\"runtime_unavailable\"}");
            Some(1)
        }
    }
}

fn try_broker_rpc_fastpath(
    args: &[String],
    orig_cwd: &Path,
    home_override: Option<&Path>,
) -> Option<i32> {
    let ctx_file = extract_option_value(args, "--context-file")?;
    let (ctx_path, effective_cwd) = resolve_existing_path(&ctx_file, orig_cwd, home_override);
    let ctx_json = read_text_utf8_strip_bom(&ctx_path).ok()?;
    let db_str = json_get_str(&ctx_json, "database")?;
    let db_raw = PathBuf::from(&db_str);
    let db_path = if db_raw.is_absolute() {
        db_raw
    } else {
        resolve_existing_path(&db_str, &effective_cwd, home_override).0
    };
    let file_name = db_path.file_name()?.to_string_lossy();
    let sidecar_path = db_path.with_file_name(format!("{file_name}.rpc.json"));
    let sidecar_json = read_text_utf8_strip_bom(&sidecar_path).ok()?;
    let token = json_get_str(&sidecar_json, "token")?;
    let port = json_get_i64(&sidecar_json, "port")
        .filter(|&v| v > 0 && v <= 65535)
        .map(|v| v as u16)?;
    let req = json!({
        "token": token,
        "argv": args,
        "cwd": effective_cwd.to_string_lossy(),
    })
    .to_string();
    let read_timeout = if args.first().map(|s| s.as_str()) == Some("wait") {
        240
    } else {
        120
    };
    match tcp_json_line_ex(port, &req, read_timeout) {
        RpcOutcome::Ok(resp) => {
            if let Some(val) = parse_json_object(&resp) {
                if let Some(line) = val.get("line").and_then(|v| v.as_str()) {
                    let exit_code =
                        val.get("exit_code").and_then(|v| v.as_i64()).unwrap_or(0) as i32;
                    write_stdout_line(line);
                    return Some(exit_code);
                }
            }
            // Broker already received and answered the request; NEVER return None (no Python replay).
            write_stdout_line(
                &json!({
                    "ok": false,
                    "code": "CONSOLE_RPC_INVALID_RESPONSE",
                    "error": "本地 Broker RPC 返回了无效回执（缺少 line 字段）；请先查询状态，不要重复提交。"
                })
                .to_string(),
            );
            Some(1)
        }
        RpcOutcome::ConnectFailed => None,
        RpcOutcome::InterruptedAfterSend => {
            // Request was already transmitted to the live RPC server; do NOT replay via Python fallback.
            write_stdout_line(
                "{\"ok\":false,\"code\":\"CONSOLE_RPC_INTERRUPTED\",\"error\":\"本地 Broker RPC 在等待回执期间中断或超时；请先查询状态，不要盲目重复提交。\"}",
            );
            Some(1)
        }
    }
}

fn fallback_python_cli(
    orig_args: &[String],
    clean_args: &[String],
    home: Option<&Path>,
    orig_cwd: &Path,
) -> i32 {
    let adjusted_orig = absolutize_caller_path_args(orig_args, orig_cwd, home);
    let adjusted_clean = absolutize_caller_path_args(clean_args, orig_cwd, home);
    if let Ok(exe) = env::current_exe() {
        if let Some(dir) = exe.parent() {
            // Frozen runtime sibling QQBot.exe --module cli
            let sibling_qqbot = dir.join("QQBot.exe");
            if sibling_qqbot.is_file() {
                let mut cmd = Command::new(&sibling_qqbot);
                if let Some(h) = home {
                    cmd.arg("--home").arg(h);
                }
                cmd.arg("--module").arg("cli").args(&adjusted_orig);
                if let Ok(status) = cmd.status() {
                    return status.code().unwrap_or(1);
                }
            }
            // Source tree fallback: locate src/console_tools/cli.py
            let mut cursor = Some(dir);
            while let Some(d) = cursor {
                for candidate in [
                    d.join("console_tools").join("cli.py"),
                    d.join("src").join("console_tools").join("cli.py"),
                ] {
                    if candidate.is_file() {
                        let parent = d.parent().unwrap_or(d);
                        let mut bases: Vec<&Path> = vec![d, parent];
                        if let Some(h) = home {
                            bases.push(h);
                        }
                        let python = find_python_executable_in_bases(&bases);
                        let mut cmd = Command::new(python);
                        cmd.arg("-X").arg("utf8").arg(&candidate);
                        if let Some(h) = home {
                            cmd.arg("--home").arg(h);
                        }
                        cmd.args(&adjusted_clean);
                        cmd.current_dir(orig_cwd);
                        if let Ok(status) = cmd.status() {
                            return status.code().unwrap_or(1);
                        }
                    }
                }
                cursor = d.parent();
            }
        }
    }
    write_stdout_line(
        "{\"ok\":false,\"code\":\"CLI_FALLBACK_UNAVAILABLE\",\"error\":\"未能连接本地 Broker RPC 且找不到 Python CLI 回退路径。\"}",
    );
    1
}

fn main() {
    let raw_args: Vec<String> = env::args().skip(1).collect();
    let mut home_override: Option<PathBuf> = None;
    let mut launcher_check = false;
    let mut clean_args: Vec<String> = Vec::with_capacity(raw_args.len());
    let mut idx = 0usize;
    while idx < raw_args.len() {
        let arg = &raw_args[idx];
        let allow_home_flag =
            clean_args.is_empty() || matches!(clean_args.first().map(|s| s.as_str()), Some("mcp"));
        if allow_home_flag {
            if arg == "--home" {
                if idx + 1 >= raw_args.len() || raw_args[idx + 1].is_empty() {
                    write_stdout_line("{\"ok\":false,\"code\":\"CLI_ARGUMENT_ERROR\",\"error\":\"缺少 --home 目录路径。\"}");
                    process::exit(2);
                }
                home_override = Some(PathBuf::from(&raw_args[idx + 1]));
                idx += 2;
                continue;
            }
            if let Some(rest) = arg.strip_prefix("--home=") {
                if rest.is_empty() {
                    write_stdout_line("{\"ok\":false,\"code\":\"CLI_ARGUMENT_ERROR\",\"error\":\"缺少 --home 目录路径。\"}");
                    process::exit(2);
                }
                home_override = Some(PathBuf::from(rest));
                idx += 1;
                continue;
            }
        }
        if clean_args.is_empty()
            && matches!(arg.as_str(), "--check" | "--check-dependencies")
        {
            launcher_check = true;
        }
        clean_args.push(arg.clone());
        idx += 1;
    }

    let orig_cwd = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let home_dir = home_override.clone().unwrap_or_else(|| orig_cwd.clone());

    if launcher_check {
        let code = fallback_python_cli(
            &clean_args,
            &clean_args,
            home_override.as_deref(),
            &orig_cwd,
        );
        process::exit(code);
    }

    // Fast Path 0: --version / -V parity with unified workspace version
    if clean_args.len() == 1 && matches!(clean_args[0].as_str(), "--version" | "-V") {
        let out = json!({
            "ok": true,
            "version": qqbot_core::APP_VERSION,
            "console_version": qqbot_core::CONSOLE_VERSION,
            "runtime": "rust",
        });
        write_stdout_line(&out.to_string());
        process::exit(0);
    }

    // Fast Path 0.5: Native Rust diagnostics, status, personas, direct OneBot WS, logs, locks, hygiene
    let has_ctx_file = extract_option_value(&clean_args, "--context-file").is_some();
    if !has_ctx_file {
        let wants_sub_help = clean_args
            .get(1..)
            .map(|rest| rest.iter().any(|a| matches!(a.as_str(), "--help" | "-h" | "help")))
            .unwrap_or(false);
        match clean_args.first().map(|s| s.as_str()) {
            Some("status") => {
                if wants_sub_help {
                    write_stdout_line(&json!({
                        "ok": true,
                        "usage": "qqbot_cli status [--config PATH] [--no-probe]",
                        "description": "快速检查 QQBot 核心 PID、激活人设、OneBot v11 WS 连通性、配置健康、残留锁与 gemini-web-mcp 状态"
                    }).to_string());
                    process::exit(0);
                }
                let cfg_arg = extract_option_value(&clean_args[1..], "--config");
                let no_probe = clean_args[1..].iter().any(|a| a == "--no-probe");
                let (ok, val) = mcp::handlers::handle_status(&home_dir, cfg_arg.as_deref(), !no_probe);
                write_stdout_line(&val.to_string());
                process::exit(if ok { 0 } else { 1 });
            }
            Some("personas") => {
                if wants_sub_help {
                    write_stdout_line(&json!({
                        "ok": true,
                        "usage": "qqbot_cli personas [list|active|switch <NAME_OR_ID>]",
                        "description": "查看或原子切换 personas.yaml 当前激活人设（自动保留 .bak 备份）"
                    }).to_string());
                    process::exit(0);
                }
                let sub = clean_args.get(1).map(|s| s.as_str()).unwrap_or("list");
                let target = if sub == "switch" {
                    extract_option_value(&clean_args[2..], "--name")
                        .or_else(|| clean_args.get(2).cloned())
                } else {
                    None
                };
                let (ok, val) = mcp::handlers::handle_personas(&home_dir, sub, target.as_deref());
                write_stdout_line(&val.to_string());
                process::exit(if ok { 0 } else { 1 });
            }
            Some("onebot") => {
                if wants_sub_help || clean_args.len() < 2 {
                    write_stdout_line(&json!({
                        "ok": true,
                        "usage": "qqbot_cli onebot <ACTION> [--params JSON] [--ws-url URL] [--token TOK] [--config PATH] [--timeout SECS]",
                        "description": "低延迟原生 OneBot v11 WebSocket JSON-RPC 直连调用"
                    }).to_string());
                    process::exit(if wants_sub_help { 0 } else { 2 });
                }
                let action = clean_args.get(1).cloned().unwrap_or_default();
                let params: Value = match extract_option_value(&clean_args[1..], "--params") {
                    Some(raw) => match serde_json::from_str::<Value>(&raw) {
                        Ok(v) if v.is_object() => v,
                        Ok(_) => {
                            write_stdout_line(&json!({
                                "ok": false,
                                "code": "CLI_ARGUMENT_ERROR",
                                "error": "--params 必须是 JSON 对象，例如 '{\"group_id\":123}'"
                            }).to_string());
                            process::exit(2);
                        }
                        Err(err) => {
                            write_stdout_line(&json!({
                                "ok": false,
                                "code": "CLI_ARGUMENT_ERROR",
                                "error": format!("--params JSON 解析失败: {err}")
                            }).to_string());
                            process::exit(2);
                        }
                    },
                    None => json!({}),
                };
                let mut req = json!({"action": action, "params": params});
                if let Some(ws) = extract_option_value(&clean_args[1..], "--ws-url") {
                    req["ws_url"] = json!(ws);
                }
                if let Some(tok) = extract_option_value(&clean_args[1..], "--token") {
                    req["access_token"] = json!(tok);
                }
                if let Some(cfg) = extract_option_value(&clean_args[1..], "--config") {
                    req["config"] = json!(cfg);
                }
                if let Some(to) = extract_option_value(&clean_args[1..], "--timeout")
                    .and_then(|s| s.parse::<u64>().ok())
                {
                    req["timeout_secs"] = json!(to);
                }
                let (ok, val) = mcp::handlers::handle_onebot(&home_dir, &req);
                write_stdout_line(&val.to_string());
                process::exit(if ok { 0 } else { 1 });
            }
            Some("send")
                if extract_option_value(&clean_args[1..], "--group").is_some()
                    || extract_option_value(&clean_args[1..], "--user").is_some()
                    || wants_sub_help =>
            {
                if wants_sub_help {
                    write_stdout_line(&json!({
                        "ok": true,
                        "usage": "qqbot_cli send (--group GID | --user UID) (--text TEXT | --text-file FILE | --stdin) [--reply-to MSG_ID] [--mention UID] [--ws-url URL] [--config PATH]",
                        "description": "通过原生 OneBot v11 WebSocket 低延迟直发群聊或私聊消息"
                    }).to_string());
                    process::exit(0);
                }
                let text = if let Some(inline) = extract_option_value(&clean_args[1..], "--text") {
                    inline
                } else if let Some(tf) = extract_option_value(&clean_args[1..], "--text-file") {
                    let resolved = resolve_existing_path(&tf, &orig_cwd, Some(&home_dir)).0;
                    match read_text_utf8_strip_bom_lf(&resolved) {
                        Ok(t) => t,
                        Err(err) => {
                            write_stdout_line(&json!({"ok": false, "error": format!("读取 --text-file 失败: {err}")}).to_string());
                            process::exit(1);
                        }
                    }
                } else if clean_args[1..].iter().any(|a| a == "--stdin") {
                    let mut buf = Vec::new();
                    let _ = io::stdin().read_to_end(&mut buf);
                    decode_text_auto_bom_lf(&buf)
                } else {
                    String::new()
                };
                let mut req = json!({ "text": text });
                if let Some(g) = extract_option_value(&clean_args[1..], "--group") {
                    req["group_id"] = json!(g);
                }
                if let Some(u) = extract_option_value(&clean_args[1..], "--user") {
                    req["user_id"] = json!(u);
                }
                if let Some(rt) = extract_option_value(&clean_args[1..], "--reply-to") {
                    req["reply_to"] = json!(rt);
                }
                if let Some(m) = extract_option_value(&clean_args[1..], "--mention") {
                    req["mention"] = json!(m);
                }
                if let Some(ws) = extract_option_value(&clean_args[1..], "--ws-url") {
                    req["ws_url"] = json!(ws);
                }
                if let Some(cfg) = extract_option_value(&clean_args[1..], "--config") {
                    req["config"] = json!(cfg);
                }
                let (ok, val) = mcp::handlers::handle_send(&home_dir, &req);
                write_stdout_line(&val.to_string());
                process::exit(if ok { 0 } else { 1 });
            }
            Some("logs") => {
                if wants_sub_help {
                    write_stdout_line(&json!({
                        "ok": true,
                        "usage": "qqbot_cli logs [--kind runtime|crash|fault] [--level ALL|ERROR|WARN|INFO] [--search TEXT] [--max-bytes N]",
                        "description": "快速查看 core_runtime / core_crash / core_fault 尾部日志并按级别与关键词过滤"
                    }).to_string());
                    process::exit(0);
                }
                let req = json!({
                    "kind": extract_option_value(&clean_args[1..], "--kind").unwrap_or_else(|| "runtime".to_string()),
                    "level": extract_option_value(&clean_args[1..], "--level").unwrap_or_else(|| "ALL".to_string()),
                    "search": extract_option_value(&clean_args[1..], "--search").unwrap_or_default(),
                    "max_bytes": extract_option_value(&clean_args[1..], "--max-bytes")
                        .and_then(|s| s.parse::<u64>().ok())
                        .unwrap_or(12_288),
                });
                let (ok, val) = mcp::handlers::handle_logs(&home_dir, &req);
                write_stdout_line(&val.to_string());
                process::exit(if ok { 0 } else { 1 });
            }
            _ => {}
        }
    }

    if clean_args.first().map(|s| s.as_str()) == Some("doctor") {
        let cfg_arg = extract_option_value(&clean_args[1..], "--config")
            .unwrap_or_else(|| "config.yaml".to_string());
        let cfg_path = if Path::new(&cfg_arg).is_absolute() {
            PathBuf::from(&cfg_arg)
        } else {
            home_dir.join(&cfg_arg)
        };
        let rep = doctor::collect_doctor_report(&home_dir, &cfg_path).to_cli_json();
        write_stdout_line(&rep.to_string());
        process::exit(0);
    }
    if clean_args.first().map(|s| s.as_str()) == Some("faults") {
        let rep = qqbot_core::logging::analyze_logs(&home_dir.join("data/logs"));
        write_stdout_line(&json!({"ok": true, "faults": rep}).to_string());
        process::exit(0);
    }
    if clean_args.first().map(|s| s.as_str()) == Some("locks") {
        let clean = clean_args[1..]
            .iter()
            .any(|a| a == "--clean-stale" || a == "--clean");
        let locks = qqbot_core::lifecycle::inspect_webchat_locks(&home_dir.join("data"), clean);
        write_stdout_line(&json!({"ok": true, "cleaned": clean, "locks": locks}).to_string());
        process::exit(0);
    }
    if clean_args.first().map(|s| s.as_str()) == Some("hygiene") {
        let apply = clean_args[1..].iter().any(|a| a == "--prune-old-releases")
            && clean_args[1..].iter().any(|a| a == "--yes");
        if apply {
            let res = qqbot_core::hygiene::prune_old_releases(&home_dir, true);
            write_stdout_line(&json!({"ok": res.failed.is_empty(), "prune": res}).to_string());
            process::exit(if res.failed.is_empty() { 0 } else { 1 });
        } else {
            let rep = qqbot_core::hygiene::inspect_hygiene(&home_dir);
            write_stdout_line(&json!({"ok": true, "hygiene": rep}).to_string());
            process::exit(0);
        }
    }

    // Fast Path 1: Embedded single-source-of-truth help / schema (< 2ms)
    if clean_args.is_empty()
        || (clean_args.len() == 1 && matches!(clean_args[0].as_str(), "help" | "-h" | "--help"))
    {
        write_stdout_line(HELP_SNAPSHOT);
        process::exit(0);
    }
    if clean_args.len() == 1 && clean_args[0] == "schema" {
        write_stdout_line(SCHEMA_SNAPSHOT);
        process::exit(0);
    }

    // Fast Path 1.5: Native PCM16 audio validation & crossfade joining (< 2ms, zero ffmpeg)
    if clean_args[0] == "pcm-validate" {
        process::exit(pcm::run_pcm_validate(&clean_args[1..]));
    }
    if clean_args[0] == "pcm-join" {
        process::exit(pcm::run_pcm_join(&clean_args[1..]));
    }

    // Fast Path 1.55: Native stdio JSON-RPC 2.0 MCP server (zero GUI, zero Python overhead)
    if clean_args[0] == "mcp" {
        process::exit(mcp::run_stdio(&home_dir));
    }

    // Fast Path 1.6: Native gemini-web-worker bridge & preview (< 5ms)
    if matches!(clean_args[0].as_str(), "web-worker" | "worker") {
        process::exit(web_worker_cli::run(&clean_args[1..], &home_dir));
    }

    // Fast Path 2: Native webchat sidecar TCP dispatch (< 4ms)
    if clean_args[0] == "webchat" {
        if let Some(code) = try_webchat_fastpath(&clean_args[1..], &home_dir, &orig_cwd) {
            process::exit(code);
        }
    }

    // Fast Path 3: Warm ConsoleBroker local RPC (< 5ms)
    if let Some(code) = try_broker_rpc_fastpath(&clean_args, &orig_cwd, home_override.as_deref()) {
        process::exit(code);
    }

    // Fallback: Offline DB or complex local invocation delegates seamlessly to Python CLI
    let code = fallback_python_cli(
        &clean_args,
        &clean_args,
        home_override.as_deref(),
        &orig_cwd,
    );
    process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::BufRead;

    #[test]
    fn json_top_level_key_ignores_nested_shadow() {
        let sample = r#"{"nested":{"database":"wrong.db","exit_code":99},"database":"real.db","exit_code":0,"ok":true}"#;
        assert_eq!(json_get_str(sample, "database").as_deref(), Some("real.db"));
        assert_eq!(json_get_i64(sample, "exit_code"), Some(0));
        assert_eq!(json_get_bool(sample, "ok"), Some(true));
    }

    #[test]
    fn json_get_bool_rejects_trailing_garbage() {
        assert_eq!(json_get_bool(r#"{"ok":truefoo}"#, "ok"), None);
        assert_eq!(json_get_bool(r#"{"ok":falsebar}"#, "ok"), None);
        assert_eq!(json_get_bool(r#"{"ok":"true"}"#, "ok"), None);
        assert_eq!(json_get_bool(r#"{"ok":true}"#, "ok"), Some(true));
        assert_eq!(json_get_bool(r#"{"ok":false}"#, "ok"), Some(false));
    }

    #[test]
    fn json_string_unescapes_surrogate_and_quotes() {
        let sample = r#"{"line":"{\"text\":\"hi \\\"ok\\\" \uD83D\uDE00\"}"}"#;
        let line = json_get_str(sample, "line").expect("line");
        assert!(line.contains("\"hi \\\"ok\\\" 😀\"") || line.contains("😀"));
    }

    #[test]
    fn sha256_matches_known_vector() {
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn extract_option_supports_both_forms() {
        let args: Vec<String> = vec![
            "status".into(),
            "--context-file=ctx.json".into(),
            "--namespace".into(),
            "onebot:a".into(),
        ];
        assert_eq!(
            extract_option_value(&args, "--context-file").as_deref(),
            Some("ctx.json")
        );
        assert_eq!(
            extract_option_value(&args, "--namespace").as_deref(),
            Some("onebot:a")
        );
        assert_eq!(extract_option_value(&args, "--missing"), None);
    }

    #[test]
    fn decode_text_handles_utf8_and_utf16_boms() {
        let mut u16le = vec![0xFFu8, 0xFEu8];
        for ch in "你好\r\n世界".encode_utf16() {
            u16le.extend_from_slice(&ch.to_le_bytes());
        }
        assert_eq!(decode_text_auto_bom_lf(&u16le), "你好\n世界");

        let mut u16be = vec![0xFEu8, 0xFFu8];
        for ch in "你好".encode_utf16() {
            u16be.extend_from_slice(&ch.to_be_bytes());
        }
        assert_eq!(decode_text_auto_bom_lf(&u16be), "你好");

        let u8bom = "\u{feff}hello\r\nworld".as_bytes();
        assert_eq!(decode_text_auto_bom_lf(u8bom), "hello\nworld");
    }

    #[test]
    fn resolve_runtime_db_path_matches_only_top_level_key() {
        let tmp = env::temp_dir().join(format!("qqbot_db_path_{}", process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let cfg = tmp.join("config.yaml");
        fs::write(
            &cfg,
            "other:\n  runtime_database_path: nested_wrong.sqlite3\n# runtime_database_path: comment.sqlite3\n",
        )
        .unwrap();
        assert_eq!(
            resolve_runtime_db_path(&tmp, None, &tmp),
            tmp.join("data").join("runtime.sqlite3")
        );
        fs::write(&cfg, "runtime_database_path: \"top #1.sqlite3\" # note\n").unwrap();
        assert_eq!(
            resolve_runtime_db_path(&tmp, None, &tmp),
            tmp.join("top #1.sqlite3")
        );
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn broker_rpc_missing_line_returns_error_without_replay() {
        use std::net::TcpListener;
        use std::thread;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            if let Ok((mut stream, _)) = listener.accept() {
                let mut reader = io::BufReader::new(stream.try_clone().unwrap());
                let mut req = String::new();
                let _ = reader.read_line(&mut req);
                let _ = stream.write_all(b"{\"exit_code\":0}\n");
                let _ = stream.flush();
            }
        });

        let tmp = env::temp_dir().join(format!("qqbot_rpc_noline_{}", process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let db = tmp.join("rt.sqlite3");
        let sidecar = tmp.join("rt.sqlite3.rpc.json");
        let ctx = tmp.join("ctx.json");
        fs::write(&sidecar, json!({"token":"tok","port":port}).to_string()).unwrap();
        fs::write(&ctx, json!({"database":db.to_string_lossy()}).to_string()).unwrap();

        let args = vec![
            "status".into(),
            "--context-file".into(),
            ctx.to_string_lossy().into_owned(),
        ];
        let code = try_broker_rpc_fastpath(&args, &tmp, Some(&tmp));
        let _ = handle.join();
        let _ = fs::remove_dir_all(&tmp);
        assert_eq!(code, Some(1));
    }

    #[test]
    fn embedded_snapshots_expose_web_task_and_capability() {
        assert!(HELP_SNAPSHOT.contains("\"web-task\""));
        assert!(SCHEMA_SNAPSHOT.contains("\"web-task\""));
        assert!(SCHEMA_SNAPSHOT.contains("\"capability\""));
    }

    #[test]
    fn webchat_fastpath_auto_selects_single_account_and_skips_help() {
        use std::net::TcpListener;
        use std::sync::{Arc, Mutex};
        use std::thread;

        let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
        let port = listener.local_addr().unwrap().port();
        let seen_ops: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
        let seen_clone = Arc::clone(&seen_ops);
        let handle = thread::spawn(move || {
            for _ in 0..2 {
                if let Ok((mut stream, _)) = listener.accept() {
                    let mut reader = io::BufReader::new(stream.try_clone().unwrap());
                    let mut line = String::new();
                    let _ = reader.read_line(&mut line);
                    seen_clone.lock().unwrap().push(line.trim().to_string());
                    let _ = stream.write_all(b"{\"ok\":true,\"urls\":[]}\n");
                    let _ = stream.flush();
                }
            }
        });

        let tmp = env::temp_dir().join(format!("qqbot_rust_wc_{}", process::id()));
        let data_dir = tmp.join("data");
        let _ = fs::create_dir_all(&data_dir);
        let ns = "onebot:solo";
        let digest = &sha256_hex(ns.as_bytes())[..24];
        let sidecar = data_dir.join(format!("runtime.sqlite3.webchat-{digest}.json"));
        let sidecar_body = json!({
            "namespace": ns,
            "token": "tok123",
            "port": port,
        })
        .to_string();
        fs::write(&sidecar, sidecar_body).expect("write sidecar");

        let help_args: Vec<String> = vec!["list-urls".into(), "--help".into()];
        assert_eq!(try_webchat_fastpath(&help_args, &tmp, &tmp), None);

        assert_eq!(
            try_webchat_fastpath(&["accounts".into(), "--bogus".into()], &tmp, &tmp),
            None
        );
        assert_eq!(
            try_webchat_fastpath(
                &[
                    "status".into(),
                    "--text".into(),
                    "a".into(),
                    "--stdin".into()
                ],
                &tmp,
                &tmp
            ),
            None
        );
        assert_eq!(
            try_webchat_fastpath(&["status".into(), "--turn-id".into()], &tmp, &tmp),
            None
        );
        assert_eq!(
            try_webchat_fastpath(
                &[
                    "status".into(),
                    "--config".into(),
                    "does_not_exist.yaml".into()
                ],
                &tmp,
                &tmp
            ),
            None
        );

        let args: Vec<String> = vec![
            "bind-channel-url".into(),
            "--scope".into(),
            "onebot:solo:group:1".into(),
            "--channel".into(),
            "media:image".into(),
            "--title".into(),
            "画图".into(),
            "--conversation-url".into(),
            "https://gemini.google.com/app/abc123".into(),
        ];
        let code = try_webchat_fastpath(&args, &tmp, &tmp);
        let _ = handle.join();
        let _ = fs::remove_dir_all(&tmp);

        assert_eq!(code, Some(0));
        let captured = seen_ops.lock().unwrap();
        assert_eq!(captured.len(), 2);
        assert!(captured[0].contains("\"operation\":\"ping\""));
        assert!(captured[1].contains("\"operation\":\"bind-channel-url\""));
        assert!(captured[1].contains("\"channel\":\"media:image\""));
        assert!(captured[1].contains("\"title\":\"画图\""));
    }
}
