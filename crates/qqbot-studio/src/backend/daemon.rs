//! Core daemon lifecycle management (spawn, stop, live control-plane probing).

use qqbot_core::lifecycle;
use qqbot_core::logging;
use qqbot_core::net;
use serde_json::{json, Value};
use std::env;
use std::fs::{self, OpenOptions};
use std::io::{Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};

pub fn query_control_plane_status(port: u16, token: &str) -> Option<Value> {
    let addr = format!("127.0.0.1:{port}").parse().ok()?;
    let mut stream = std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(200)).ok()?;
    let _ = stream.set_read_timeout(Some(Duration::from_millis(250)));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(200)));
    let req = format!(
        "GET /status HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(req.as_bytes()).ok()?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).ok()?;
    let text = String::from_utf8_lossy(&raw);
    let (head, body) = text.split_once("\r\n\r\n")?;
    if !head.lines().next().unwrap_or("").contains(" 200 ") {
        return None;
    }
    serde_json::from_str::<Value>(body.trim()).ok()
}

pub fn has_live_rust_control_plane(home: &Path) -> Option<(u32, f64, u16, String)> {
    let ctrl = home.join("data/rust_core_control.json");
    let raw = fs::read_to_string(&ctrl).ok()?;
    let val = serde_json::from_str::<Value>(&raw).ok()?;
    let pid = val.get("pid").and_then(|v| v.as_u64()).unwrap_or(0) as u32;
    let create_time = val
        .get("create_time")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0);
    let port = val.get("port").and_then(|v| v.as_u64()).unwrap_or(0) as u16;
    let token = val
        .get("token")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let ct_valid = if cfg!(windows) {
        create_time.is_finite() && create_time > 0.0
    } else {
        create_time.is_finite() && create_time >= 0.0
    };
    if pid > 0
        && port > 0
        && !token.is_empty()
        && ct_valid
        && lifecycle::is_pid_and_create_time_alive(pid, create_time)
    {
        Some((pid, create_time, port, token))
    } else {
        None
    }
}

pub fn spawn_core_daemon(home: &Path, config_path: &Path) -> Result<Value, String> {
    if let Some((pid, _ct, port, _tok)) = has_live_rust_control_plane(home) {
        return Ok(json!({
            "state": "running",
            "running": true,
            "pid": pid,
            "control_port": port,
            "already_running": true,
        }));
    }
    if let Some(existing) = lifecycle::read_core_pid(home) {
        if lifecycle::is_pid_record_alive(&existing) {
            return Ok(json!({
                "state": "running",
                "running": true,
                "pid": existing.pid,
                "already_running": true,
            }));
        }
    }
    let bin_name = if cfg!(windows) {
        "qqbot_core.exe"
    } else {
        "qqbot_core"
    };
    let exe_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()));
    let candidates = [
        exe_dir.as_ref().map(|d| d.join(bin_name)),
        Some(home.join("target/release").join(bin_name)),
        Some(home.join("target/debug").join(bin_name)),
    ];
    let core_exe = candidates
        .into_iter()
        .flatten()
        .find(|p| p.is_file())
        .ok_or_else(|| {
            format!("未找到 {bin_name}，请先执行 cargo build --release -p qqbot-daemon")
        })?;
    let boot_log = home.join("data/logs/core_boot_stderr.log");
    if let Some(parent) = boot_log.parent() {
        let _ = fs::create_dir_all(parent);
    }
    let stderr_stdio = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(true)
        .open(&boot_log)
        .map(Stdio::from)
        .unwrap_or_else(|_| Stdio::null());
    let mut cmd = Command::new(&core_exe);
    cmd.arg("--home")
        .arg(home)
        .arg("--config")
        .arg(config_path)
        .arg("--supervise")
        .current_dir(home)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(stderr_stdio);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动 qqbot_core 失败: {e}"))?;
    let cpid = child.id();
    let deadline = Instant::now() + Duration::from_millis(2500);
    let mut ready_port: Option<u16> = None;
    while Instant::now() < deadline {
        if let Ok(Some(status)) = child.try_wait() {
            let err_tail = logging::read_tail_utf8(&boot_log, 4096)
                .unwrap_or_default()
                .trim()
                .to_string();
            let detail = if err_tail.is_empty() {
                lifecycle::describe_exit_code(status.code())
            } else {
                err_tail
            };
            return Err(format!("qqbot_core 启动后立即退出: {detail}"));
        }
        if let Some((ctrl_pid, _ct, port, _tok)) = has_live_rust_control_plane(home) {
            if ctrl_pid == cpid
                && net::probe_tcp_blocking("127.0.0.1", port, Duration::from_millis(80))
            {
                ready_port = Some(port);
                break;
            }
        }
        thread::sleep(Duration::from_millis(50));
    }
    let _ = thread::Builder::new()
        .name("studio-core-reap".to_string())
        .spawn(move || {
            let _ = child.wait();
        });
    let ready = ready_port.is_some();
    Ok(json!({
        "state": if ready { "running" } else { "starting" },
        "running": ready,
        "ready": ready,
        "started": true,
        "pid": cpid,
        "control_port": ready_port,
        "binary": core_exe.display().to_string(),
    }))
}

pub fn stop_core_daemon(home: &Path, wait_exit: bool) -> Value {
    if let Some((pid, create_time, port, token)) = has_live_rust_control_plane(home) {
        if let Ok(addr) = format!("127.0.0.1:{port}").parse() {
            if let Ok(mut stream) =
                std::net::TcpStream::connect_timeout(&addr, Duration::from_millis(800))
            {
                let _ = stream.set_read_timeout(Some(Duration::from_millis(1200)));
                let req = format!(
                    "POST /stop HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                );
                if stream.write_all(req.as_bytes()).is_ok() {
                    let mut resp = String::new();
                    let _ = stream.read_to_string(&mut resp);
                    let accepted = resp
                        .lines()
                        .next()
                        .map(|l| l.contains(" 200 "))
                        .unwrap_or(false);
                    if accepted {
                        if wait_exit {
                            let deadline = Instant::now() + Duration::from_secs(12);
                            while Instant::now() < deadline
                                && lifecycle::is_pid_and_create_time_alive(pid, create_time)
                            {
                                thread::sleep(Duration::from_millis(100));
                            }
                        }
                        let still_alive = lifecycle::is_pid_and_create_time_alive(pid, create_time);
                        return json!({
                            "stopped": !still_alive,
                            "state": if still_alive { "stopping" } else { "stopped" },
                            "running": still_alive,
                            "pid": if still_alive { json!(pid) } else { Value::Null },
                            "method": "control_plane",
                        });
                    }
                }
            }
        }
    }
    if let Some(rec) = lifecycle::read_core_pid(home) {
        if lifecycle::is_pid_record_alive(&rec) {
            let signaled = lifecycle::send_graceful_stop_signal(rec.pid);
            if signaled && wait_exit {
                let deadline = Instant::now() + Duration::from_secs(8);
                while Instant::now() < deadline && lifecycle::is_pid_record_alive(&rec) {
                    thread::sleep(Duration::from_millis(100));
                }
            }
            let still_alive = lifecycle::is_pid_record_alive(&rec);
            return json!({
                "stopped": !still_alive,
                "state": if still_alive { "stopping" } else { "stopped" },
                "running": still_alive,
                "method": "signal",
            });
        }
    }
    json!({
        "stopped": false,
        "state": "stopped",
        "running": false,
        "reason": "no_active_core_process"
    })
}
