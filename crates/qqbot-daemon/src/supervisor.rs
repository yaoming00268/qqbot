//! Worker process supervision, backoff/circuit-breaker, graceful stop, and self-test.

use crate::control::{
    remove_control_descriptor, run_control_server, write_control_descriptor, DaemonState,
};
use crate::CliOptions;
use parking_lot::RwLock;
use qqbot_core::config;
use qqbot_core::lifecycle::{self, BackoffBreaker};
use qqbot_core::logging;
use qqbot_core::net;
use qqbot_core::{
    canonicalize_clean, crypto_random_hex, find_python_executable, find_working_python_executable,
    APP_VERSION,
};
use serde_json::{json, Value};
use std::env;
use std::fs;
use std::net::SocketAddr;
use std::path::{Component, Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::net::TcpListener;
use tokio::process::Command;
use tokio::sync::Notify;

pub(crate) fn resolve_config_path(home: &Path, config_file: &str) -> PathBuf {
    let p = PathBuf::from(config_file);
    if p.is_absolute() {
        p
    } else {
        home.join(p)
    }
}

fn resolve_default_worker(home: &Path, cfg_path: &Path) -> (String, Vec<String>) {
    let exe_dir = env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|d| d.to_path_buf()));
    resolve_default_worker_with_exe_dir(home, cfg_path, exe_dir.as_deref())
}

fn resolve_default_worker_with_exe_dir(
    home: &Path,
    cfg_path: &Path,
    exe_dir: Option<&Path>,
) -> (String, Vec<String>) {
    resolve_default_worker_inner(home, cfg_path, exe_dir, find_working_python_executable(home))
}

fn resolve_default_worker_inner(
    home: &Path,
    cfg_path: &Path,
    exe_dir: Option<&Path>,
    working_py: Option<String>,
) -> (String, Vec<String>) {
    let main_py = home.join("src").join("main.py");
    if main_py.is_file() {
        if let Some(py) = working_py {
            let args = vec![
                "-X".to_string(),
                "utf8".to_string(),
                "-u".to_string(),
                main_py.display().to_string(),
                "--home".to_string(),
                home.display().to_string(),
                "--config".to_string(),
                cfg_path.display().to_string(),
            ];
            return (py, args);
        }
    }

    let frozen_bin = if cfg!(windows) { "QQBot.exe" } else { "QQBot" };

    // Portable/frozen bundle layout: qqbot_core.exe sits right next to QQBot.exe
    // while --home points to a separate writable data directory.
    if let Some(dir) = exe_dir {
        let sibling_exe = dir.join(frozen_bin);
        if sibling_exe.is_file() {
            return (
                sibling_exe.display().to_string(),
                vec![
                    "--home".to_string(),
                    home.display().to_string(),
                    "--config".to_string(),
                    cfg_path.display().to_string(),
                ],
            );
        }
    }

    // Fallback to active PyInstaller runtime (or runtime/QQBot) when no working Python exists
    // or source tree is absent.
    let active_txt = home.join("runtime/active-runtime.txt");
    if let Ok(name) = config::read_text_utf8_strip_bom(&active_txt) {
        let rel = name
            .trim_start_matches('\u{feff}')
            .trim()
            .replace('\\', "/");
        let rel = rel.trim_start_matches("./");
        let rel_path = Path::new(rel);
        let safe_rel = !rel.is_empty()
            && !rel_path.components().any(|c| {
                matches!(
                    c,
                    Component::ParentDir | Component::RootDir | Component::Prefix(_)
                )
            });
        if safe_rel {
            let exe = home.join("runtime").join(rel_path).join(frozen_bin);
            if exe.is_file() {
                return (
                    exe.display().to_string(),
                    vec![
                        "--home".to_string(),
                        home.display().to_string(),
                        "--config".to_string(),
                        cfg_path.display().to_string(),
                    ],
                );
            }
        }
    }
    let default_runtime_exe = home.join("runtime").join("QQBot").join(frozen_bin);
    if default_runtime_exe.is_file() {
        return (
            default_runtime_exe.display().to_string(),
            vec![
                "--home".to_string(),
                home.display().to_string(),
                "--config".to_string(),
                cfg_path.display().to_string(),
            ],
        );
    }

    let entry = if main_py.is_file() {
        main_py.display().to_string()
    } else {
        "src/main.py".to_string()
    };
    (
        find_python_executable(home),
        vec![
            "-X".to_string(),
            "utf8".to_string(),
            "-u".to_string(),
            entry,
        ],
    )
}

pub(crate) async fn run_supervisor(opts: CliOptions) -> anyhow::Result<i32> {
    let home = canonicalize_clean(&opts.home);
    let cfg_path = resolve_config_path(&home, &opts.config_file);
    let log_dir = home.join("data/logs");
    logging::init_diagnostics(&log_dir)?;

    // Check existing live PID guard (with creation-time verification) to avoid duplicate core instances.
    if let Some(existing) = lifecycle::read_core_pid(&home) {
        if existing.pid != std::process::id() && lifecycle::is_pid_record_alive(&existing) {
            anyhow::bail!(
                "检测到 QQBot 核心已在运行 (pid={}, mode={}, runtime={})，拒绝重复启动。",
                existing.pid,
                existing.mode,
                existing.runtime
            );
        }
    }

    let snap = config::load_cached(&cfg_path)?;
    for issue in snap.health_issues(&home) {
        logging::log_line(
            if issue.severity == "error" {
                "WARNING"
            } else {
                "INFO"
            },
            "ConfigHealth",
            &format!(
                "[{}] {} | 建议: {}",
                issue.code, issue.message, issue.remediation
            ),
        );
    }

    // Reap genuinely dead-owner stale webchat locks before launching worker.
    let data_dir = home.join("data");
    let cleaned =
        tokio::task::spawn_blocking(move || lifecycle::inspect_webchat_locks(&data_dir, true))
            .await
            .unwrap_or_default();
    let removed_locks = cleaned.iter().filter(|l| l.removed).count();
    if removed_locks > 0 {
        logging::info(
            "Lifecycle",
            &format!("已清理 {removed_locks} 个失活进程残留的 webchat 锁文件。"),
        );
    }

    lifecycle::write_core_pid(&home, &snap.bot_mode, "rust-supervisor")?;
    let token = crypto_random_hex(32);
    let bind_addr = SocketAddr::from(([127, 0, 0, 1], opts.control_port));
    let listener = match TcpListener::bind(bind_addr).await {
        Ok(l) => l,
        Err(_) => TcpListener::bind(SocketAddr::from(([127, 0, 0, 1], 0))).await?,
    };
    let actual_port = listener.local_addr()?.port();
    if let Err(err) = write_control_descriptor(&home, actual_port, &token) {
        logging::warn("qqbot_core", &format!("写入控制面描述文件失败: {err}"));
    }

    let state = Arc::new(DaemonState {
        home: home.clone(),
        config_path: cfg_path.clone(),
        started_at: Instant::now(),
        started_unix: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0),
        token,
        stop_flag: AtomicBool::new(false),
        stop_notify: Notify::new(),
        worker_pid: AtomicU32::new(0),
        worker_restarts: AtomicU32::new(0),
        last_exit_desc: RwLock::new(String::new()),
        last_worker_state: RwLock::new("starting".to_string()),
        config_snap: RwLock::new(snap.clone()),
    });

    logging::info(
        "qqbot_core",
        &format!(
            "QQBot Rust Core v{APP_VERSION} 已启动 (mode={}, control=http://127.0.0.1:{actual_port})",
            snap.bot_mode
        ),
    );

    if opts.probe_onebot && snap.onebot_enabled {
        let onebot_token = config::read_onebot_access_token(&cfg_path);
        match net::probe_onebot_ws(
            &snap.onebot_ws_url,
            onebot_token.as_deref(),
            Duration::from_secs(2),
        )
        .await
        {
            Ok(msg) => logging::info("OneBotProbe", &format!("{} -> {msg}", snap.onebot_ws_url)),
            Err(err) => logging::warn(
                "OneBotProbe",
                &format!("{} 暂不可用: {err}", snap.onebot_ws_url),
            ),
        }
    }

    let server_state = Arc::clone(&state);
    let server_task = tokio::spawn(run_control_server(listener, server_state));

    // Ctrl+C handler triggers graceful worker stop.
    let sig_state = Arc::clone(&state);
    tokio::spawn(async move {
        if tokio::signal::ctrl_c().await.is_ok() {
            logging::info("qqbot_core", "收到 Ctrl+C，正在平滑停止子进程...");
            sig_state.stop_flag.store(true, Ordering::SeqCst);
            sig_state.stop_notify.notify_waiters();
        }
    });

    let (default_exe, default_args) = resolve_default_worker(&home, &cfg_path);
    let has_custom_worker = opts.worker_exe.is_some();
    let worker_exe = opts.worker_exe.unwrap_or(default_exe);
    let worker_args = if has_custom_worker {
        opts.worker_args
    } else if !opts.worker_args.is_empty() {
        let mut merged = default_args;
        merged.extend(opts.worker_args);
        merged
    } else {
        default_args
    };
    let stop_file_path = home
        .join("data")
        .join(format!("rust_stop_request.{}.flag", std::process::id()));
    let _ = fs::remove_file(&stop_file_path);
    let stop_grace = Duration::from_secs(opts.stop_grace_secs);

    let mut breaker = BackoffBreaker::new(
        Duration::from_secs(2),
        Duration::from_secs(60),
        opts.max_restarts,
    );

    let mut final_code = 0i32;
    loop {
        if state.stop_flag.load(Ordering::SeqCst) {
            break;
        }
        let _ = fs::remove_file(&stop_file_path);
        let run_started = Instant::now();
        *state.last_worker_state.write() = "running".to_string();

        let mut cmd = Command::new(&worker_exe);
        cmd.args(&worker_args)
            .current_dir(&home)
            .env("PYTHONIOENCODING", "utf-8")
            .env("PYTHONUTF8", "1")
            .env("QQBOT_SUPERVISED_BY_RUST", "1")
            .env("QQBOT_STOP_FILE", &stop_file_path)
            .env("QQBOT_HOME", &home)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        #[cfg(windows)]
        {
            const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            const CREATE_SUSPENDED: u32 = 0x0000_0004;
            cmd.creation_flags(CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_SUSPENDED);
        }

        let job = lifecycle::ProcessJob::new_kill_on_close();
        let mut child = match cmd.spawn() {
            Ok(c) => c,
            Err(err) => {
                logging::error(
                    "Supervisor",
                    &format!("启动工作进程失败 ({worker_exe}): {err}"),
                );
                final_code = 1;
                break;
            }
        };

        let cpid = child.id().unwrap_or(0);
        #[cfg(windows)]
        {
            if let (Some(ref j), Some(raw_handle)) = (&job, child.raw_handle()) {
                if !unsafe { j.assign_process_handle(raw_handle) } {
                    logging::warn(
                        "Supervisor",
                        "无法将工作进程加入 Windows Job Object；强杀时可能无法联动终止子孙进程。",
                    );
                }
            }
            if !lifecycle::resume_process_threads(cpid) {
                logging::error("Supervisor", "无法恢复工作进程主线程，终止该实例。");
                let _ = child.kill().await;
                let _ = child.wait().await;
                final_code = 1;
                break;
            }
        }

        state.worker_pid.store(cpid, Ordering::Relaxed);
        logging::info(
            "Supervisor",
            &format!("已拉起工作进程 pid={cpid}: {worker_exe}"),
        );

        // Drain stdout/stderr concurrently while preserving Python log severity levels.
        let out_handle = child.stdout.take().map(|out| {
            tokio::spawn(async move {
                let mut reader = BufReader::new(out).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    let level = logging::classify_worker_log_level(&line, false);
                    logging::log_line(level, "Worker", &line);
                }
            })
        });
        let err_handle = child.stderr.take().map(|err| {
            tokio::spawn(async move {
                let mut reader = BufReader::new(err).lines();
                while let Ok(Some(line)) = reader.next_line().await {
                    let level = logging::classify_worker_log_level(&line, true);
                    logging::log_line(level, "WorkerErr", &line);
                }
            })
        });

        let stop_notified = state.stop_notify.notified();
        tokio::pin!(stop_notified);
        let status_opt = if state.stop_flag.load(Ordering::SeqCst) {
            graceful_stop_child(&mut child, cpid, &stop_file_path, stop_grace, job.as_ref()).await;
            None
        } else {
            tokio::select! {
                _ = &mut stop_notified => {
                    graceful_stop_child(&mut child, cpid, &stop_file_path, stop_grace, job.as_ref()).await;
                    None
                }
                res = child.wait() => {
                    res.ok()
                }
            }
        };
        drop(job);

        if let Some(h) = out_handle {
            let _ = tokio::time::timeout(Duration::from_secs(2), h).await;
        }
        if let Some(h) = err_handle {
            let _ = tokio::time::timeout(Duration::from_secs(2), h).await;
        }
        let _ = fs::remove_file(&stop_file_path);
        state.worker_pid.store(0, Ordering::Relaxed);

        if state.stop_flag.load(Ordering::SeqCst) {
            *state.last_worker_state.write() = "stopped".to_string();
            break;
        }

        let code = status_opt.and_then(|s| s.code());
        let desc = lifecycle::describe_exit_code(code);
        let uptime = run_started.elapsed();
        *state.last_exit_desc.write() = desc.clone();
        logging::warn(
            "Supervisor",
            &format!("工作进程退出: {desc} (运行时长 {}s)", uptime.as_secs()),
        );

        // Reap any lockfile orphaned by a crashed worker before considering restart.
        let lock_dir = home.join("data");
        let _ =
            tokio::task::spawn_blocking(move || lifecycle::inspect_webchat_locks(&lock_dir, true))
                .await;

        match breaker.on_exit(uptime, code) {
            Some(delay) => {
                state.worker_restarts.fetch_add(1, Ordering::Relaxed);
                *state.last_worker_state.write() = format!("restarting_in_{}s", delay.as_secs());
                logging::info(
                    "Supervisor",
                    &format!(
                        "故障隔离退避：{} 秒后自动拉起 (第 {} 次连续重试)",
                        delay.as_secs(),
                        breaker.consecutive_failures()
                    ),
                );
                let backoff_notified = state.stop_notify.notified();
                tokio::pin!(backoff_notified);
                if state.stop_flag.load(Ordering::SeqCst) {
                    break;
                }
                tokio::select! {
                    _ = tokio::time::sleep(delay) => {}
                    _ = &mut backoff_notified => break,
                }
            }
            None => {
                if code == Some(0) {
                    *state.last_worker_state.write() = "exited_cleanly".to_string();
                    final_code = 0;
                } else {
                    *state.last_worker_state.write() = "circuit_open".to_string();
                    logging::error(
                        "Supervisor",
                        "连续异常崩溃超过阈值，熔断器已触发，停止自动重启。",
                    );
                    final_code = code.unwrap_or(1);
                }
                break;
            }
        }
    }

    state.stop_flag.store(true, Ordering::SeqCst);
    state.stop_notify.notify_waiters();
    let _ = tokio::time::timeout(Duration::from_secs(2), server_task).await;
    remove_control_descriptor(&home);
    lifecycle::remove_core_pid(&home, std::process::id());
    logging::info("qqbot_core", "QQBot Rust Core 已清理退出。");
    logging::flush();
    Ok(final_code)
}

async fn graceful_stop_child(
    child: &mut tokio::process::Child,
    cpid: u32,
    stop_file: &Path,
    grace: Duration,
    job: Option<&lifecycle::ProcessJob>,
) {
    logging::info(
        "Supervisor",
        &format!(
            "正在平滑停止工作进程 pid={cpid} (grace={}s)...",
            grace.as_secs()
        ),
    );
    // Signal both stop-file (works even without console, e.g. launched by GUI) and CTRL_BREAK_EVENT/SIGTERM.
    let _ = fs::write(stop_file, format!("{}\n", std::process::id()));
    let signaled = lifecycle::send_graceful_stop_signal(cpid);
    if signaled {
        logging::info(
            "Supervisor",
            &format!("已向工作进程 pid={cpid} 发送平滑停止信号。"),
        );
    }
    match tokio::time::timeout(grace, child.wait()).await {
        Ok(Ok(status)) => {
            logging::info(
                "Supervisor",
                &format!(
                    "工作进程 pid={cpid} 已平滑退出: {}",
                    lifecycle::describe_exit_code(status.code())
                ),
            );
        }
        _ => {
            logging::warn(
                "Supervisor",
                &format!("工作进程 pid={cpid} 超时未退出，执行强制终止。"),
            );
            if let Some(j) = job {
                let _ = j.terminate(1);
            }
            let _ = child.kill().await;
            let _ = child.wait().await;
        }
    }
    let _ = fs::remove_file(stop_file);
}

pub(crate) async fn run_self_test() -> anyhow::Result<Value> {
    let dir = env::temp_dir().join(format!("qqbot_core_selftest_{}", std::process::id()));
    let _ = fs::remove_dir_all(&dir);
    fs::create_dir_all(dir.join("data/logs"))?;
    let cfg = dir.join("config.yaml");
    fs::write(
        &cfg,
        "bot:\n  mode: onebot\nbilibili:\n  enabled: true\n  auto_listen: true\n  room_id: 0\n",
    )?;
    // Drop a stale webchat lockfile with an impossible PID.
    let stale_lock = dir.join("data/runtime.sqlite3.webchat-self.json.lock");
    fs::write(
        &stale_lock,
        "\n{\"pid\":99999999,\"namespace\":\"onebot:self\"}",
    )?;

    let snap = config::load_cached(&cfg)?;
    let issues = snap.health_issues(&dir);
    assert!(issues
        .iter()
        .any(|i| i.code == "BILIBILI_AUTO_LISTEN_NO_ROOM"));

    let listener = TcpListener::bind(SocketAddr::from(([127, 0, 0, 1], 0))).await?;
    let port = listener.local_addr()?.port();
    let token = "selftest-token".to_string();
    let st = Arc::new(DaemonState {
        home: dir.clone(),
        config_path: cfg.clone(),
        started_at: Instant::now(),
        started_unix: 0,
        token: token.clone(),
        stop_flag: AtomicBool::new(false),
        stop_notify: Notify::new(),
        worker_pid: AtomicU32::new(0),
        worker_restarts: AtomicU32::new(0),
        last_exit_desc: RwLock::new(String::new()),
        last_worker_state: RwLock::new("selftest".to_string()),
        config_snap: RwLock::new(snap),
    });
    let srv = tokio::spawn(run_control_server(listener, Arc::clone(&st)));

    let (health_code, health_body) = net::http_get_text(
        &format!("http://127.0.0.1:{port}/health"),
        None,
        Duration::from_secs(2),
    )
    .await?;
    let (unauth_code, _) = net::http_get_text(
        &format!("http://127.0.0.1:{port}/status"),
        None,
        Duration::from_secs(2),
    )
    .await?;
    let (status_code, status_body) = net::http_get_text(
        &format!("http://127.0.0.1:{port}/status"),
        Some(&token),
        Duration::from_secs(2),
    )
    .await?;

    // Verify GET /doctor detects a deleted/corrupted config.yaml instead of serving stale ok=true.
    let _ = fs::remove_file(&cfg);
    let (bad_doc_code, bad_doc_body) = net::http_get_text(
        &format!("http://127.0.0.1:{port}/doctor"),
        Some(&token),
        Duration::from_secs(2),
    )
    .await?;
    let bad_doc_json: Value = serde_json::from_str(&bad_doc_body).unwrap_or(Value::Null);
    let doctor_detects_missing_cfg = bad_doc_code == 200
        && bad_doc_json.get("ok").and_then(|v| v.as_bool()) == Some(false)
        && bad_doc_json.pointer("/config/ok").and_then(|v| v.as_bool()) == Some(false)
        && bad_doc_json
            .pointer("/config/error")
            .and_then(|v| v.as_str())
            .is_some();

    st.stop_flag.store(true, Ordering::SeqCst);
    st.stop_notify.notify_waiters();
    let _ = tokio::time::timeout(Duration::from_secs(2), srv).await;

    let locks_cleaned = lifecycle::inspect_webchat_locks(&dir.join("data"), true);
    let _ = fs::remove_dir_all(&dir);

    let ok = health_code == 200
        && unauth_code == 401
        && status_code == 200
        && health_body.contains(APP_VERSION)
        && status_body.contains("BILIBILI_AUTO_LISTEN_NO_ROOM")
        && doctor_detects_missing_cfg
        && locks_cleaned.iter().any(|l| l.removed);
    Ok(json!({
        "ok": ok,
        "version": APP_VERSION,
        "health_code": health_code,
        "unauth_code": unauth_code,
        "status_code": status_code,
        "doctor_detects_missing_cfg": doctor_detects_missing_cfg,
        "stale_lock_cleaned": locks_cleaned.iter().any(|l| l.removed),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_test_dir(tag: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!(
            "qqbot_daemon_test_{tag}_{}_{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        fs::create_dir_all(&dir).expect("create temp test dir");
        dir
    }

    #[test]
    fn resolves_sibling_frozen_worker_in_portable_layout() {
        let root = temp_test_dir("portable");
        let pkg_dir = root.join("QQBot-portable");
        let home_dir = pkg_dir.join("data");
        fs::create_dir_all(&home_dir).unwrap();
        let cfg_path = home_dir.join("config.yaml");
        let frozen_bin = if cfg!(windows) { "QQBot.exe" } else { "QQBot" };
        let sibling_exe = pkg_dir.join(frozen_bin);
        fs::write(&sibling_exe, b"stub").unwrap();

        let (exe, args) = resolve_default_worker_with_exe_dir(&home_dir, &cfg_path, Some(&pkg_dir));
        assert_eq!(PathBuf::from(&exe), sibling_exe);
        assert_eq!(
            args,
            vec![
                "--home".to_string(),
                home_dir.display().to_string(),
                "--config".to_string(),
                cfg_path.display().to_string(),
            ]
        );

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn prefers_source_main_py_over_sibling_frozen_worker() {
        let root = temp_test_dir("source_first");
        let src_dir = root.join("src");
        let exe_dir = root.join("target/release");
        fs::create_dir_all(&src_dir).unwrap();
        fs::create_dir_all(&exe_dir).unwrap();
        let main_py = src_dir.join("main.py");
        fs::write(&main_py, b"print('ok')").unwrap();
        let frozen_bin = if cfg!(windows) { "QQBot.exe" } else { "QQBot" };
        fs::write(exe_dir.join(frozen_bin), b"stub").unwrap();
        let cfg_path = root.join("config.yaml");

        let (exe, args) = resolve_default_worker_inner(
            &root,
            &cfg_path,
            Some(&exe_dir),
            Some("python-with-deps".to_string()),
        );
        assert_eq!(exe, "python-with-deps");
        assert!(args.iter().any(|a| Path::new(a) == main_py));

        let _ = fs::remove_dir_all(&root);
    }

    #[test]
    fn falls_back_to_frozen_worker_when_no_working_python() {
        let root = temp_test_dir("frozen_fallback");
        let src_dir = root.join("src");
        let rt_dir = root.join("runtime/QQBot");
        fs::create_dir_all(&src_dir).unwrap();
        fs::create_dir_all(&rt_dir).unwrap();
        fs::write(src_dir.join("main.py"), b"print('ok')").unwrap();
        let frozen_bin = if cfg!(windows) { "QQBot.exe" } else { "QQBot" };
        let frozen_exe = rt_dir.join(frozen_bin);
        fs::write(&frozen_exe, b"stub").unwrap();
        let cfg_path = root.join("config.yaml");

        let (exe, args) = resolve_default_worker_inner(&root, &cfg_path, None, None);
        assert_eq!(PathBuf::from(&exe), frozen_exe);
        assert_eq!(
            args,
            vec![
                "--home".to_string(),
                root.display().to_string(),
                "--config".to_string(),
                cfg_path.display().to_string(),
            ]
        );

        let _ = fs::remove_dir_all(&root);
    }
}
