//! Native Rust CLI handler for `qqbot_cli web-worker <subcommand>`.
//!
//! Brings `gemini-web-worker` (`gemini-web-mcp`) workflow directly into `qqbot_cli`:
//! status, offline humanize/typing preview, DAG batch validation + dispatch,
//! context retention policy toggle, anti-crash remote deletion, DOM probe,
//! and Google Drive artifact collection.

use qqbot_core::encode_path_segment;
use qqbot_core::web_worker::{
    build_typing_telemetry, humanize_prompt, validate_dag, DriveOutputMode, DriveSettings,
    HumanizeMode, TypingPreset, WebWorkerClient,
};
use serde_json::{json, Value};
use std::fs;
use std::io::{self, Write};
use std::path::Path;
use std::time::Duration;

fn write_json_line(val: &Value) {
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{val}");
    let _ = out.flush();
}

fn flag_val(args: &[String], flag: &str) -> Option<String> {
    let mut i = 0;
    while i < args.len() {
        if args[i] == flag {
            return args.get(i + 1).cloned();
        }
        if let Some(rest) = args[i].strip_prefix(&format!("{flag}=")) {
            return Some(rest.to_string());
        }
        i += 1;
    }
    None
}

fn has_flag(args: &[String], flag: &str) -> bool {
    args.iter().any(|a| a == flag)
}

fn first_positional(args: &[String]) -> Option<String> {
    let value_flags = [
        "--prompt",
        "--title",
        "--mode",
        "--model",
        "--attach",
        "--image",
        "--drive-file",
        "--humanize",
        "--typing",
        "--drive",
        "--drive-folder-id",
        "--format",
        "--subtask-id",
        "--parent-task-id",
        "--state",
        "--timeout",
        "--file",
        "--keep",
        "--auto-delete",
        "--tag",
        "--file-id",
        "--drive-url",
        "--query",
        "--folder-id",
        "--conv-id",
        "--binary",
        "--data-dir",
        "--config",
        "--max",
    ];
    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        if value_flags.contains(&a) {
            i += 2;
            continue;
        }
        if a.starts_with("--") {
            i += 1;
            continue;
        }
        return Some(a.to_string());
    }
    None
}

fn help_json() -> Value {
    json!({
        "ok": true,
        "command": "qqbot_cli web-worker",
        "subcommands": {
            "status": "检查 gemini-web-mcp 守护状态、登录态、槽位与 gdrive 可用性",
            "preview": "--prompt TEXT [--humanize none|light|natural] [--typing paste|natural|careful|brisk|stealth] [--drive off|auto|force] [--subtask-id ID]",
            "submit": "--prompt TEXT [--title T] [--mode task|agent|...] [--model auto|neon|helium] [--attach FILE]... [--image IMG]... [--drive-file ID]... [--keep-context] [--drive off|auto|force] [--humanize ...] [--typing paste|...] [--wait] [--timeout SECS]",
            "batch": "--file subtasks.json [--parent-task-id ID] [--wait] [--timeout SECS]",
            "list": "[--parent-task-id ID] [--state STATE]",
            "get": "<conv_id>",
            "wait": "<conv_id> [--timeout SECS]",
            "send": "<conv_id> --prompt TEXT [--keep-context] [--drive off|auto|force] [--wait] [--timeout SECS]",
            "policy": "<conv_id> --keep true|false [--auto-delete true|false]",
            "collect": "<conv_id>",
            "delete": "<conv_id> [--force] [--purge]",
            "open|focus": "<conv_id|__login__>",
            "probe": "[conv_id]",
            "drive-list": "[--query Q] [--folder-id ID] [--max N]",
            "drive-collect": "[--tag TAG | --file-id ID | --drive-url URL] [--format md|txt|csv|pdf] [--folder-id ID] [--conv-id ID]",
            "show|hide|shutdown": "控制可选 WebView2 控制台窗口或关闭后台守护"
        }
    })
}

pub fn run(args: &[String], home_dir: &Path) -> i32 {
    if args.is_empty() || matches!(args[0].as_str(), "help" | "-h" | "--help") {
        write_json_line(&help_json());
        return 0;
    }
    let sub = args[0].as_str();
    let rest = &args[1..];
    let bin_override = flag_val(rest, "--binary");
    let data_override = flag_val(rest, "--data-dir");
    let client = WebWorkerClient::discover(bin_override.as_deref(), data_override.as_deref());
    let timeout_secs = flag_val(rest, "--timeout")
        .and_then(|s| s.parse::<u64>().ok())
        .unwrap_or(180)
        .clamp(5, 1800);
    let req_timeout = Duration::from_secs(timeout_secs + 15);

    match sub {
        "status" => {
            write_json_line(&client.status_blocking());
            0
        }
        "preview" => {
            let prompt = flag_val(rest, "--prompt").unwrap_or_default();
            if prompt.trim().is_empty() {
                write_json_line(&json!({"ok": false, "error": "缺少 --prompt"}));
                return 2;
            }
            let hmode = flag_val(rest, "--humanize")
                .and_then(|s| HumanizeMode::parse(&s))
                .unwrap_or(HumanizeMode::Light);
            let preset = flag_val(rest, "--typing")
                .and_then(|s| TypingPreset::parse(&s))
                .unwrap_or(TypingPreset::Paste);
            let dmode = flag_val(rest, "--drive")
                .and_then(|s| DriveOutputMode::parse(&s))
                .unwrap_or(DriveOutputMode::Auto);
            let sid = flag_val(rest, "--subtask-id").unwrap_or_else(|| "preview".to_string());
            let fmt = flag_val(rest, "--format");
            let folder = flag_val(rest, "--drive-folder-id");
            let humanized = humanize_prompt(
                &prompt,
                hmode,
                dmode,
                &DriveSettings::default(),
                &sid,
                fmt.as_deref(),
                folder.as_deref(),
            );
            let telemetry = build_typing_telemetry(&humanized.output, preset, 2026_1223);
            write_json_line(&json!({
                "ok": true,
                "engine": "rust-local-preview",
                "humanized": humanized,
                "typing_telemetry": telemetry,
            }));
            0
        }
        "submit" => {
            let prompt = flag_val(rest, "--prompt").unwrap_or_default();
            if prompt.trim().is_empty() {
                write_json_line(&json!({"ok": false, "error": "缺少 --prompt"}));
                return 2;
            }
            let keep = has_flag(rest, "--keep-context");
            let wait = has_flag(rest, "--wait");
            let mut body = json!({
                "prompt": prompt,
                "task_mode": flag_val(rest, "--mode").unwrap_or_else(|| "task".to_string()),
                "humanize_mode": flag_val(rest, "--humanize").unwrap_or_else(|| "light".to_string()),
                "typing_preset": flag_val(rest, "--typing").unwrap_or_else(|| "paste".to_string()),
                "drive_output": flag_val(rest, "--drive").unwrap_or_else(|| "auto".to_string()),
                "keep_context": keep,
                "auto_delete_on_collect": !keep,
                "wait": wait,
                "wait_timeout_secs": timeout_secs,
            });
            if let Some(m) = flag_val(rest, "--model") {
                if !m.trim().is_empty() && !m.eq_ignore_ascii_case("auto") {
                    body["model"] = json!(m.trim());
                }
            }
            let collect_multi = |flag: &str| -> Vec<String> {
                let mut out = Vec::new();
                let prefix = format!("{flag}=");
                let mut i = 0;
                while i < rest.len() {
                    if rest[i] == flag && i + 1 < rest.len() {
                        out.push(rest[i + 1].clone());
                        i += 2;
                        continue;
                    }
                    if let Some(v) = rest[i].strip_prefix(&prefix) {
                        out.push(v.to_string());
                    }
                    i += 1;
                }
                out
            };
            let mut attachment_specs: Vec<Value> = Vec::new();
            for path in collect_multi("--attach") {
                if !path.trim().is_empty() {
                    attachment_specs.push(json!({"kind": "file", "path": path.trim()}));
                }
            }
            for path in collect_multi("--image") {
                if !path.trim().is_empty() {
                    attachment_specs.push(json!({"kind": "image", "path": path.trim()}));
                }
            }
            for url in collect_multi("--drive-file") {
                if !url.trim().is_empty() {
                    attachment_specs.push(json!({"kind": "drive", "drive_url": url.trim()}));
                }
            }
            if !attachment_specs.is_empty() {
                body["attachments"] = Value::Array(attachment_specs);
            }
            if let Some(t) = flag_val(rest, "--title") {
                body["title"] = json!(t);
            }
            if let Some(s) = flag_val(rest, "--subtask-id") {
                body["subtask_id"] = json!(s);
            }
            if let Some(p) = flag_val(rest, "--parent-task-id") {
                body["parent_task_id"] = json!(p);
            }
            if let Some(f) = flag_val(rest, "--format") {
                body["expected_output_format"] = json!(f);
            }
            if let Some(fid) = flag_val(rest, "--drive-folder-id") {
                body["drive_folder_id"] = json!(fid);
            }
            emit_call(
                client
                    .dispatch_action("submit", &body, req_timeout)
                    .map_err(|(_, e)| e),
            )
        }
        "batch" => {
            let Some(file_arg) = flag_val(rest, "--file") else {
                write_json_line(&json!({"ok": false, "error": "缺少 --file subtasks.json"}));
                return 2;
            };
            let path = if Path::new(&file_arg).is_absolute() {
                file_arg.into()
            } else {
                home_dir.join(file_arg)
            };
            let raw = match fs::read_to_string(&path) {
                Ok(s) => s,
                Err(e) => {
                    write_json_line(
                        &json!({"ok": false, "error": format!("读取任务文件失败: {e}")}),
                    );
                    return 1;
                }
            };
            let parsed: Value = match serde_json::from_str(&raw) {
                Ok(v) => v,
                Err(e) => {
                    write_json_line(&json!({"ok": false, "error": format!("JSON 无效: {e}")}));
                    return 2;
                }
            };
            let subtasks_arr = if let Some(arr) = parsed.get("subtasks").and_then(|v| v.as_array())
            {
                arr.clone()
            } else if let Some(arr) = parsed.as_array() {
                arr.clone()
            } else {
                write_json_line(
                    &json!({"ok": false, "error": "任务文件需为数组或包含 subtasks 字段的对象。"}),
                );
                return 2;
            };
            if let Err(err) = validate_dag(&subtasks_arr) {
                write_json_line(&json!({"ok": false, "code": "INVALID_DAG", "error": err}));
                return 2;
            }
            let body = json!({
                "parent_task_id": flag_val(rest, "--parent-task-id")
                    .or_else(|| parsed.get("parent_task_id").and_then(|v| v.as_str()).map(String::from)),
                "subtasks": subtasks_arr,
                "wait_all": has_flag(rest, "--wait"),
                "wait_timeout_secs": timeout_secs,
            });
            emit_call(client.call_blocking("POST", "/api/batch", Some(&body), true, req_timeout))
        }
        "list" => {
            let mut qs = Vec::new();
            if let Some(p) = flag_val(rest, "--parent-task-id") {
                qs.push(format!("parent_task_id={}", encode_path_segment(&p)));
            }
            if let Some(s) = flag_val(rest, "--state") {
                qs.push(format!("state={}", encode_path_segment(&s)));
            }
            let path = if qs.is_empty() {
                "/api/conversations".to_string()
            } else {
                format!("/api/conversations?{}", qs.join("&"))
            };
            emit_call(client.call_blocking("GET", &path, None, false, Duration::from_secs(10)))
        }
        "get" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            if cid.is_empty() || matches!(cid.as_str(), "." | "..") {
                write_json_line(&json!({"ok": false, "error": "无效 conv_id"}));
                return 2;
            }
            let path = format!("/api/conversations/{}", encode_path_segment(&cid));
            emit_call(client.call_blocking("GET", &path, None, false, Duration::from_secs(10)))
        }
        "wait" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            let body = json!({"conv_id": cid, "timeout_secs": timeout_secs});
            emit_call(
                client
                    .dispatch_action("wait", &body, req_timeout)
                    .map_err(|(_, e)| e),
            )
        }
        "send" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            let prompt = flag_val(rest, "--prompt").unwrap_or_default();
            if prompt.trim().is_empty() {
                write_json_line(&json!({"ok": false, "error": "缺少 --prompt"}));
                return 2;
            }
            let mut body = json!({
                "conv_id": cid,
                "prompt": prompt,
                "wait": has_flag(rest, "--wait"),
                "wait_timeout_secs": timeout_secs,
            });
            if has_flag(rest, "--keep-context") {
                body["keep_context"] = json!(true);
            }
            if let Some(h) = flag_val(rest, "--humanize") {
                body["humanize_mode"] = json!(h);
            }
            if let Some(d) = flag_val(rest, "--drive") {
                body["drive_output"] = json!(d);
            }
            emit_call(
                client
                    .dispatch_action("send", &body, req_timeout)
                    .map_err(|(_, e)| e),
            )
        }
        "policy" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            let keep = match flag_val(rest, "--keep").as_deref() {
                Some("true") | Some("1") | Some("yes") | Some("keep") => true,
                Some("false") | Some("0") | Some("no") | Some("drop") => false,
                _ => {
                    write_json_line(&json!({"ok": false, "error": "请指定 --keep true|false"}));
                    return 2;
                }
            };
            let mut body = json!({"conv_id": cid, "keep_context": keep});
            if let Some(ad) = flag_val(rest, "--auto-delete") {
                body["auto_delete_on_collect"] = json!(matches!(ad.as_str(), "true" | "1" | "yes"));
            }
            emit_call(client.call_blocking(
                "POST",
                "/api/policy",
                Some(&body),
                false,
                Duration::from_secs(15),
            ))
        }
        "collect" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            emit_call(client.call_blocking(
                "POST",
                "/api/collect",
                Some(&json!({"conv_id": cid})),
                false,
                Duration::from_secs(30),
            ))
        }
        "delete" => {
            let Some(cid) = first_positional(rest) else {
                write_json_line(&json!({"ok": false, "error": "缺少 conv_id"}));
                return 2;
            };
            let body = json!({
                "conv_id": cid,
                "force": has_flag(rest, "--force"),
                "purge_local_record": has_flag(rest, "--purge"),
            });
            emit_call(client.call_blocking(
                "POST",
                "/api/delete",
                Some(&body),
                false,
                Duration::from_secs(30),
            ))
        }
        "open" | "focus" => {
            let cid = first_positional(rest).unwrap_or_else(|| "__login__".to_string());
            let _ = client.call_blocking(
                "POST",
                "/api/window",
                Some(&json!({"visible": true})),
                true,
                Duration::from_secs(10),
            );
            emit_call(client.call_blocking(
                "POST",
                "/api/focus",
                Some(&json!({"conv_id": cid})),
                true,
                Duration::from_secs(20),
            ))
        }
        "probe" => {
            let cid = first_positional(rest).unwrap_or_else(|| "__login__".to_string());
            emit_call(client.call_blocking(
                "POST",
                "/api/probe",
                Some(&json!({"conv_id": cid})),
                true,
                Duration::from_secs(25),
            ))
        }
        "drive-list" => {
            let max = flag_val(rest, "--max")
                .and_then(|s| s.parse::<u64>().ok())
                .unwrap_or(25);
            let mut body = json!({"max": max});
            if let Some(q) = flag_val(rest, "--query") {
                body["query"] = json!(q);
            }
            if let Some(fid) = flag_val(rest, "--folder-id") {
                body["folder_id"] = json!(fid);
            }
            emit_call(client.call_blocking(
                "POST",
                "/api/drive/list",
                Some(&body),
                true,
                Duration::from_secs(30),
            ))
        }
        "drive-collect" => {
            let mut body = json!({
                "export_format": flag_val(rest, "--format").unwrap_or_else(|| "md".to_string()),
            });
            if let Some(tag) = flag_val(rest, "--tag") {
                body["artifact_tag"] = json!(tag);
            }
            if let Some(fid) = flag_val(rest, "--file-id") {
                body["file_id"] = json!(fid);
            }
            if let Some(url) = flag_val(rest, "--drive-url") {
                body["drive_url"] = json!(url);
            }
            if let Some(folder) = flag_val(rest, "--folder-id") {
                body["folder_id"] = json!(folder);
            }
            if let Some(cid) = flag_val(rest, "--conv-id") {
                body["conv_id"] = json!(cid);
            }
            emit_call(client.call_blocking(
                "POST",
                "/api/drive/collect",
                Some(&body),
                true,
                Duration::from_secs(90),
            ))
        }
        "show" => emit_call(client.call_blocking(
            "POST",
            "/api/window",
            Some(&json!({"visible": true})),
            true,
            Duration::from_secs(10),
        )),
        "hide" => emit_call(client.call_blocking(
            "POST",
            "/api/window",
            Some(&json!({"visible": false})),
            false,
            Duration::from_secs(10),
        )),
        "shutdown" => emit_call(client.call_blocking(
            "POST",
            "/api/shutdown",
            Some(&json!({})),
            false,
            Duration::from_secs(10),
        )),
        other => {
            write_json_line(
                &json!({"ok": false, "error": format!("未知 web-worker 子命令: {other}")}),
            );
            2
        }
    }
}

fn emit_call(res: Result<Value, String>) -> i32 {
    match res {
        Ok(val) => {
            let ok = val.get("ok").and_then(|v| v.as_bool()).unwrap_or(true);
            write_json_line(&val);
            if ok {
                0
            } else {
                1
            }
        }
        Err(err) => {
            write_json_line(&json!({"ok": false, "error": err}));
            1
        }
    }
}
