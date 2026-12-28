//! Native Rust stdio JSON-RPC 2.0 MCP server for QQBot (`qqbot_cli mcp`).

pub mod handlers;
pub mod schema;

use qqbot_core::APP_VERSION;
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};
use std::path::Path;

const PROTOCOL_VERSION: &str = "2024-11-05";

fn write_rpc_line(out: &mut io::StdoutLock<'_>, msg: &Value) {
    let _ = writeln!(out, "{msg}");
    let _ = out.flush();
}

/// Runs the stdio JSON-RPC 2.0 MCP server loop.
pub fn run_stdio(home: &Path) -> i32 {
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut out = stdout.lock();

    for line_res in stdin.lock().lines() {
        let Ok(raw) = line_res else {
            break;
        };
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        let req: Value = match serde_json::from_str(trimmed) {
            Ok(v) => v,
            Err(err) => {
                write_rpc_line(
                    &mut out,
                    &json!({
                        "jsonrpc": "2.0",
                        "id": Value::Null,
                        "error": {"code": -32700, "message": format!("parse error: {err}")}
                    }),
                );
                continue;
            }
        };
        let id = req.get("id").cloned();
        let method = req.get("method").and_then(|v| v.as_str()).unwrap_or("");
        let params = req.get("params").cloned().unwrap_or_else(|| json!({}));

        if id.is_none() || method.starts_with("notifications/") {
            continue;
        }
        let req_id = id.unwrap_or(Value::Null);

        let resp = match method {
            "initialize" => {
                let client_proto = params
                    .get("protocolVersion")
                    .and_then(|v| v.as_str())
                    .unwrap_or(PROTOCOL_VERSION);
                json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": client_proto,
                        "capabilities": { "tools": {} },
                        "serverInfo": {
                            "name": "qqbot-mcp",
                            "version": APP_VERSION,
                        }
                    }
                })
            }
            "ping" => json!({"jsonrpc": "2.0", "id": req_id, "result": {}}),
            "tools/list" => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": { "tools": schema::tools_schema() }
            }),
            "resources/list" => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": { "resources": [] }
            }),
            "prompts/list" => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": { "prompts": [] }
            }),
            "tools/call" => {
                let name = params.get("name").and_then(|v| v.as_str()).unwrap_or("");
                let tool_args = params
                    .get("arguments")
                    .cloned()
                    .unwrap_or_else(|| json!({}));
                let (ok, payload) = handlers::dispatch_tool(home, name, &tool_args);
                json!({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{ "type": "text", "text": payload.to_string() }],
                        "isError": !ok
                    }
                })
            }
            other => json!({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": { "code": -32601, "message": format!("method not found: {other}") }
            }),
        };
        write_rpc_line(&mut out, &resp);
    }
    0
}

#[cfg(test)]
mod tests {
    use super::handlers::dispatch_tool;
    use super::schema::tools_schema;
    use serde_json::{json, Value};
    use std::env;
    use std::fs;

    #[test]
    fn tools_schema_exposes_overhauled_unified_toolset() {
        let tools = tools_schema();
        let names: Vec<&str> = tools
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|t| t.get("name").and_then(|v| v.as_str()))
            .collect();
        for required in [
            "qqbot_status",
            "qqbot_doctor",
            "qqbot_personas",
            "qqbot_onebot",
            "qqbot_send",
            "qqbot_reply",
            "qqbot_cli_call",
            "qqbot_models",
            "qqbot_logs",
            "qqbot_hygiene",
            "qqbot_worker_delegate",
        ] {
            assert!(names.contains(&required), "missing tool {required}");
        }
    }

    #[test]
    fn dispatch_logs_filter_and_personas_switch_work() {
        let tmp = env::temp_dir().join(format!("qqbot_mcp_v6_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(tmp.join("data/logs")).unwrap();
        fs::write(
            tmp.join("data/logs/core_runtime.log"),
            "INFO startup ok\nERROR boom failure\nWARN slow reply\n",
        )
        .unwrap();
        fs::write(
            tmp.join("personas.yaml"),
            "active: Alpha\npresets:\n  Alpha:\n    id: p1\n    prompt: hi\n  Beta:\n    id: p2\n    prompt: hello\n",
        )
        .unwrap();

        let (ok, val) = dispatch_tool(&tmp, "qqbot_logs", &json!({"kind": "runtime", "level": "ERROR"}));
        assert!(ok);
        let tail = val["tail"].as_str().unwrap();
        assert!(tail.contains("boom failure"));
        assert!(!tail.contains("startup ok"));

        let (ok_p, val_p) = dispatch_tool(&tmp, "qqbot_personas", &json!({"action": "switch", "name": "Beta"}));
        assert!(ok_p, "{val_p}");
        assert_eq!(val_p["active"].as_str(), Some("Beta"));
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn mcp_doctor_sets_ok_false_when_config_issues_non_empty() {
        let tmp = env::temp_dir().join(format!("qqbot_mcp_doc_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(tmp.join("data/logs")).unwrap();
        fs::write(
            tmp.join("config.yaml"),
            "bot:\n  mode: onebot\nbilibili:\n  enabled: true\n  auto_listen: true\n  room_id: 0\n",
        )
        .unwrap();
        let (ok, val) = dispatch_tool(&tmp, "qqbot_doctor", &json!({}));
        assert!(ok);
        assert_eq!(val["ok"], Value::Bool(false));
        assert!(!val["config_issues"].as_array().unwrap().is_empty());
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn mcp_reply_supports_console_broker_context_file_fastpath() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let tmp = env::temp_dir().join(format!("qqbot_mcp_reply_ctx_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        let ctx_dir = tmp.join("data").join("main_chat").join("sess1");
        fs::create_dir_all(&ctx_dir).unwrap();
        let db_path = tmp.join("data").join("console.sqlite3");
        let ctx_path = ctx_dir.join("ctx.json");
        fs::write(
            &ctx_path,
            json!({"database": db_path.to_string_lossy(), "token": "tok1"}).to_string(),
        )
        .unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let sidecar = tmp.join("data").join("console.sqlite3.rpc.json");
        fs::write(&sidecar, json!({"port": port, "token": "rpc-secret"}).to_string()).unwrap();

        let server = std::thread::spawn(move || {
            let (mut stream, _) = listener.accept().unwrap();
            let mut line = String::new();
            BufReader::new(stream.try_clone().unwrap()).read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(&line).unwrap();
            let argv = req["argv"].clone();
            let resp = json!({"exit_code": 0, "line": json!({"ok": true, "echo_argv": argv}).to_string()});
            writeln!(stream, "{resp}").unwrap();
        });

        let (ok, val) = dispatch_tool(
            &tmp,
            "qqbot_reply",
            &json!({"context_file": "sess1/ctx.json", "text": "hello!", "finish": true}),
        );
        server.join().unwrap();
        let _ = fs::remove_dir_all(&tmp);
        assert!(ok, "expected ok, got {val}");
        let inner: Value = serde_json::from_str(val["line"].as_str().unwrap()).unwrap();
        let argv = inner["echo_argv"].as_array().unwrap();
        assert!(argv.iter().any(|v| v == "reply"));
        assert!(argv.iter().any(|v| v == "hello!"));
        assert!(argv.iter().any(|v| v == "--finish"));
    }

    #[test]
    fn mcp_status_fails_on_missing_config_and_onebot_endpoint_respects_active_account() {
        let tmp = env::temp_dir().join(format!("qqbot_mcp_status_ep_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        let (ok_missing, val_missing) = dispatch_tool(
            &tmp,
            "qqbot_status",
            &json!({"config": "nonexistent.yaml", "probe_onebot": false}),
        );
        assert!(!ok_missing, "missing config must set isError/ok=false: {val_missing}");
        assert_eq!(val_missing["ok"], Value::Bool(false));

        let cfg_path = tmp.join("config.yaml");
        fs::write(
            &cfg_path,
            "onebot:\n    enabled: true\n    active_account: acc2\n    access_token: stale-top\n    accounts:\n        acc1:\n            ws_url: ws://127.0.0.1:3001\n            access_token: tok1\n        acc2:\n            ws_url: ws://127.0.0.1:3002\n            access_token: ''\n",
        )
        .unwrap();
        let (ws_url, token) = super::handlers::resolve_onebot_endpoint(&cfg_path, None, None);
        assert_eq!(ws_url, "ws://127.0.0.1:3002");
        assert_eq!(token, None, "empty active account token must NOT leak stale top-level token");
        let _ = fs::remove_dir_all(&tmp);
    }
}
