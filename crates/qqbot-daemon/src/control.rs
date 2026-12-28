//! Loopback authenticated HTTP control plane and diagnostics JSON builder for `qqbot_core`.

use parking_lot::RwLock;
use qqbot_core::config::{self, ConfigSnapshot};
use qqbot_core::doctor;
use qqbot_core::hygiene;
use qqbot_core::lifecycle;
use qqbot_core::logging;
use qqbot_core::net;
use qqbot_core::storage;
use qqbot_core::{constant_time_eq, version_info, APP_VERSION};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::Notify;

pub(crate) struct DaemonState {
    pub home: PathBuf,
    pub config_path: PathBuf,
    pub started_at: Instant,
    pub started_unix: u64,
    pub token: String,
    pub stop_flag: AtomicBool,
    pub stop_notify: Notify,
    pub worker_pid: AtomicU32,
    pub worker_restarts: AtomicU32,
    pub last_exit_desc: RwLock<String>,
    pub last_worker_state: RwLock<String>,
    pub config_snap: RwLock<Arc<ConfigSnapshot>>,
}

pub(crate) fn build_doctor_json(
    home: &Path,
    cfg_path: &Path,
    snap: &ConfigSnapshot,
    config_error: Option<&str>,
) -> Value {
    let report = doctor::collect_doctor_report_with_config(
        home,
        cfg_path,
        snap.clone(),
        config_error.map(str::to_string),
    );
    let data_dir = home.join("data");
    let core_pid = lifecycle::read_core_pid(home).map(|r| {
        json!({
            "pid": r.pid,
            "alive": lifecycle::is_pid_record_alive(&r),
            "mode": r.mode,
            "runtime": r.runtime,
            "started_at": r.started_at,
        })
    });

    let (ws_host, ws_port) = net::parse_endpoint_host_port(&snap.onebot_ws_url, 3001);
    let ports = json!({
        "onebot_ws": {
            "url": snap.onebot_ws_url,
            "host": ws_host,
            "port": ws_port,
            "open": net::probe_tcp_blocking(&ws_host, ws_port, Duration::from_millis(250)),
        },
        "bilibili_service": {
            "host": snap.bilibili_host,
            "port": snap.bilibili_port,
            "open": net::probe_tcp_blocking(&snap.bilibili_host, snap.bilibili_port, Duration::from_millis(200)),
        },
        "vtuber_service": {
            "host": snap.vtuber_host,
            "port": snap.vtuber_port,
            "open": net::probe_tcp_blocking(&snap.vtuber_host, snap.vtuber_port, Duration::from_millis(200)),
        },
        "control_plane": {
            "present": data_dir.join("rust_core_control.json").is_file(),
        }
    });

    let config_ok = report.config_error.is_none();
    json!({
        "ok": report.is_healthy_errors_only(),
        "version": version_info(),
        "home": report.home,
        "config": {
            "ok": config_ok,
            "error": report.config_error,
            "path": cfg_path.display().to_string(),
            "sha256": snap.sha256,
            "bot_mode": snap.bot_mode,
            "model_backend": snap.model_backend,
            "antigravity_default_model": snap.antigravity_default_model,
            "onebot_enabled": snap.onebot_enabled,
            "onebot_ws_url": snap.onebot_ws_url,
            "bilibili_enabled": snap.bilibili_enabled,
            "bilibili_auto_listen": snap.bilibili_auto_listen,
            "bilibili_room_id": snap.bilibili_room_id,
            "vtuber_enabled": snap.vtuber_enabled,
            "voice_enabled": snap.voice_enabled,
            "webchat_enabled": snap.webchat_enabled,
            "qq_has_secret": snap.qq_has_secret,
            "onebot_has_access_token": snap.onebot_has_access_token,
            "issues": report.config_issues,
        },
        "summary": {
            "config_errors": report.config_errors,
            "config_warnings": report.config_issues.iter().filter(|i| i.severity == "warning").count(),
            "db_errors": report.db_errors,
            "stale_locks": report.stale_locks,
            "access_violations": report.faults.access_violations,
            "split_memory_graph": storage::has_split_memory_graph(home),
            "reclaimable_release_mb": report.hygiene.reclaimable_release_mb,
        },
        "core_pid": core_pid,
        "locks": report.locks,
        "faults": report.faults,
        "databases": report.databases,
        "hygiene": report.hygiene,
        "ports": ports,
    })
}

async fn write_http_json(
    socket: &mut tokio::net::TcpStream,
    status: u16,
    reason: &str,
    body: &Value,
) {
    let payload = serde_json::to_string(body).unwrap_or_else(|_| "{}".to_string());
    let resp = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\nCache-Control: no-store\r\n\r\n{payload}",
        payload.len()
    );
    let _ = socket.write_all(resp.as_bytes()).await;
}

async fn read_http_head(socket: &mut tokio::net::TcpStream) -> Option<String> {
    let mut raw = Vec::with_capacity(1024);
    let mut chunk = [0u8; 2048];
    let deadline = tokio::time::Instant::now() + Duration::from_secs(3);
    while raw.len() < 16 * 1024 {
        let now = tokio::time::Instant::now();
        if now >= deadline {
            return None;
        }
        let n = tokio::time::timeout(deadline - now, socket.read(&mut chunk))
            .await
            .ok()?
            .ok()?;
        if n == 0 {
            break;
        }
        raw.extend_from_slice(&chunk[..n]);
        if raw.windows(4).any(|w| w == b"\r\n\r\n") || raw.windows(2).any(|w| w == b"\n\n") {
            break;
        }
    }
    if raw.is_empty() {
        return None;
    }
    Some(String::from_utf8_lossy(&raw).into_owned())
}

pub(crate) async fn run_control_server(listener: TcpListener, state: Arc<DaemonState>) {
    loop {
        if state.stop_flag.load(Ordering::SeqCst) {
            break;
        }
        let notified = state.stop_notify.notified();
        tokio::pin!(notified);
        if state.stop_flag.load(Ordering::SeqCst) {
            break;
        }
        tokio::select! {
            _ = &mut notified => break,
            accepted = listener.accept() => {
                let Ok((mut socket, _)) = accepted else { continue; };
                let st = Arc::clone(&state);
                tokio::spawn(async move {
                    let Some(req) = read_http_head(&mut socket).await else {
                        return;
                    };
                    let mut lines = req.lines();
                    let first = lines.next().unwrap_or("");
                    let mut parts = first.split_whitespace();
                    let method = parts.next().unwrap_or("");
                    let path = parts.next().unwrap_or("/");
                    let path_only = path.split('?').next().unwrap_or("/");

                    // Reject browser cross-origin requests unconditionally.
                    let mut has_origin = false;
                    let mut auth_header = String::new();
                    for line in lines {
                        if line.is_empty() {
                            break;
                        }
                        if let Some((k, v)) = line.split_once(':') {
                            if k.trim().eq_ignore_ascii_case("origin") && !v.trim().is_empty() {
                                has_origin = true;
                            } else if k.trim().eq_ignore_ascii_case("authorization") {
                                auth_header = v.trim().to_string();
                            }
                        }
                    }

                    if path_only == "/health" && method == "GET" {
                        write_http_json(
                            &mut socket,
                            200,
                            "OK",
                            &json!({
                                "ok": true,
                                "version": APP_VERSION,
                                "runtime": "rust",
                                "uptime_secs": st.started_at.elapsed().as_secs(),
                                "worker_pid": st.worker_pid.load(Ordering::Relaxed),
                            }),
                        ).await;
                        return;
                    }

                    let expected = format!("Bearer {}", st.token);
                    if has_origin || !constant_time_eq(&auth_header, &expected) {
                        write_http_json(&mut socket, 401, "Unauthorized", &json!({"ok": false, "error": "Authentication required"})).await;
                        return;
                    }

                    if path_only == "/stop" && method == "POST" {
                        st.stop_flag.store(true, Ordering::SeqCst);
                        st.stop_notify.notify_waiters();
                        write_http_json(&mut socket, 200, "OK", &json!({"ok": true, "stopping": true})).await;
                        return;
                    }

                    match (method, path_only) {
                        ("GET", "/hygiene") => {
                            let home = st.home.clone();
                            let rep = tokio::task::spawn_blocking(move || hygiene::inspect_hygiene(&home))
                                .await
                                .ok();
                            match rep {
                                Some(r) => write_http_json(&mut socket, 200, "OK", &json!({"ok": true, "hygiene": r})).await,
                                None => write_http_json(&mut socket, 500, "Internal Server Error", &json!({"ok": false, "error": "hygiene task panicked"})).await,
                            }
                        }
                        ("GET", "/logs") => {
                            let log_path = st.home.join("data/logs/core_runtime.log");
                            let tail = tokio::task::spawn_blocking(move || {
                                logging::read_tail_utf8(&log_path, 32 * 1024).unwrap_or_default()
                            })
                            .await
                            .unwrap_or_default();
                            write_http_json(&mut socket, 200, "OK", &json!({"ok": true, "tail": tail})).await;
                        }
                        ("GET", "/status") => {
                            let cfg_path = st.config_path.clone();
                            let home = st.home.clone();
                            let res = tokio::task::spawn_blocking(move || {
                                match config::load_cached(&cfg_path) {
                                    Ok(latest) => {
                                        let issues = latest.health_issues(&home);
                                        (Ok(latest), issues)
                                    }
                                    Err(err) => {
                                        let def = ConfigSnapshot::default();
                                        let issues = def.health_issues(&home);
                                        (Err(err.to_string()), issues)
                                    }
                                }
                            }).await;
                            let Ok((cfg_res, issues)) = res else {
                                write_http_json(&mut socket, 500, "Internal Server Error", &json!({"ok": false, "error": "status task panicked"})).await;
                                return;
                            };
                            let (fresh_snap, config_error) = match cfg_res {
                                Ok(latest) => {
                                    *st.config_snap.write() = Arc::clone(&latest);
                                    (latest, None)
                                }
                                Err(err) => (Arc::new(ConfigSnapshot::default()), Some(err)),
                            };
                            let config_ok = config_error.is_none();
                            write_http_json(&mut socket, 200, "OK", &json!({
                                "ok": config_ok,
                                "config_ok": config_ok,
                                "config_error": config_error,
                                "version": version_info(),
                                "pid": std::process::id(),
                                "started_at": st.started_unix,
                                "uptime_secs": st.started_at.elapsed().as_secs(),
                                "worker_pid": st.worker_pid.load(Ordering::Relaxed),
                                "worker_restarts": st.worker_restarts.load(Ordering::Relaxed),
                                "worker_state": st.last_worker_state.read().clone(),
                                "last_exit": st.last_exit_desc.read().clone(),
                                "bot_mode": if config_ok { json!(fresh_snap.bot_mode) } else { Value::Null },
                                "config_sha256": fresh_snap.sha256,
                                "config_issues": issues,
                            })).await;
                        }
                        ("GET", "/doctor") => {
                            let cfg_path = st.config_path.clone();
                            let home = st.home.clone();
                            let res = tokio::task::spawn_blocking(move || {
                                let (snap, config_error) = match config::load_cached(&cfg_path) {
                                    Ok(latest) => (Ok(latest), None),
                                    Err(err) => (Err(()), Some(err.to_string())),
                                };
                                let rep = match &snap {
                                    Ok(latest) => build_doctor_json(&home, &cfg_path, latest, None),
                                    Err(()) => build_doctor_json(
                                        &home,
                                        &cfg_path,
                                        &ConfigSnapshot::default(),
                                        config_error.as_deref(),
                                    ),
                                };
                                (snap.ok(), rep)
                            }).await;
                            match res {
                                Ok((maybe_snap, rep)) => {
                                    if let Some(latest) = maybe_snap {
                                        *st.config_snap.write() = latest;
                                    }
                                    write_http_json(&mut socket, 200, "OK", &rep).await;
                                }
                                Err(_) => {
                                    write_http_json(&mut socket, 500, "Internal Server Error", &json!({"ok": false, "error": "doctor task panicked"})).await;
                                }
                            }
                        }
                        _ => {
                            write_http_json(&mut socket, 404, "Not Found", &json!({"ok": false, "error": "Not found"})).await;
                        }
                    }
                });
            }
        }
    }
}

pub(crate) fn write_control_descriptor(
    home: &Path,
    port: u16,
    token: &str,
) -> anyhow::Result<PathBuf> {
    let dir = home.join("data");
    fs::create_dir_all(&dir)?;
    let path = dir.join("rust_core_control.json");
    let tmp = dir.join(format!("rust_core_control.{}.tmp", std::process::id()));
    let pid = std::process::id();
    let now_dur = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default();
    let create_time = lifecycle::process_create_time_unix(pid).unwrap_or(now_dur.as_secs_f64());
    let body = json!({
        "pid": pid,
        "create_time": create_time,
        "host": "127.0.0.1",
        "port": port,
        "token": token,
        "version": APP_VERSION,
        "started_at": now_dur.as_secs(),
    });
    fs::write(&tmp, serde_json::to_string_pretty(&body)?)?;
    fs::rename(&tmp, &path)?;
    Ok(path)
}

pub(crate) fn remove_control_descriptor(home: &Path) {
    let path = home.join("data/rust_core_control.json");
    if let Ok(raw) = fs::read_to_string(&path) {
        if let Ok(val) = serde_json::from_str::<Value>(&raw) {
            if val.get("pid").and_then(|v| v.as_u64()) == Some(std::process::id() as u64) {
                let _ = fs::remove_file(path);
            }
        }
    }
}
