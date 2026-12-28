//! `qqbot_core` — Native Rust Core Supervisor & Diagnostics Kernel for QQBot v6.

mod control;
mod supervisor;

use control::build_doctor_json;
use qqbot_core::config::{self, ConfigSnapshot};
use qqbot_core::hygiene;
use qqbot_core::lifecycle;
use qqbot_core::logging;
use qqbot_core::{canonicalize_clean, version_info, APP_VERSION};
use serde_json::json;
use std::env;
use std::path::PathBuf;
use supervisor::{resolve_config_path, run_self_test, run_supervisor};

pub(crate) struct CliOptions {
    pub home: PathBuf,
    pub config_file: String,
    pub mode: RunMode,
    pub json_output: bool,
    pub prune_flag: bool,
    pub confirm_yes: bool,
    pub control_port: u16,
    pub stop_grace_secs: u64,
    pub probe_onebot: bool,
    pub worker_exe: Option<String>,
    pub worker_args: Vec<String>,
    pub max_restarts: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RunMode {
    Supervise,
    Version,
    Help,
    Check,
    Doctor,
    Hygiene,
    CleanLocks,
    SelfTest,
}

fn parse_args(args: &[String]) -> Result<CliOptions, String> {
    let mut opts = CliOptions {
        home: env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
        config_file: "config.yaml".to_string(),
        mode: RunMode::Supervise,
        json_output: false,
        prune_flag: false,
        confirm_yes: false,
        control_port: 18770,
        stop_grace_secs: env::var("QQBOT_CLOSE_GRACE_SECONDS")
            .ok()
            .and_then(|s| s.parse::<f64>().ok())
            .map(|v| v.clamp(1.0, 60.0).ceil() as u64)
            .unwrap_or(10),
        probe_onebot: false,
        worker_exe: None,
        worker_args: Vec::new(),
        max_restarts: 5,
    };

    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        match a {
            "--version" | "-V" => opts.mode = RunMode::Version,
            "--help" | "-h" => opts.mode = RunMode::Help,
            "--check" => opts.mode = RunMode::Check,
            "--doctor" => opts.mode = RunMode::Doctor,
            "--hygiene" => opts.mode = RunMode::Hygiene,
            "--clean-locks" => opts.mode = RunMode::CleanLocks,
            "--self-test" => opts.mode = RunMode::SelfTest,
            "--supervise" => opts.mode = RunMode::Supervise,
            "--json" => opts.json_output = true,
            "--prune-old-releases" => opts.prune_flag = true,
            "--yes" => opts.confirm_yes = true,
            "--probe-onebot" => opts.probe_onebot = true,
            "--stop-grace-secs" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --stop-grace-secs 数值")?;
                opts.stop_grace_secs = v
                    .parse::<u64>()
                    .map_err(|_| "无效的 --stop-grace-secs")?
                    .clamp(1, 60);
            }
            "--home" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --home 目录路径")?;
                opts.home = PathBuf::from(v);
            }
            s if s.starts_with("--home=") => {
                opts.home = PathBuf::from(&s["--home=".len()..]);
            }
            "--config" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --config 文件路径")?;
                opts.config_file = v.clone();
            }
            s if s.starts_with("--config=") => {
                opts.config_file = s["--config=".len()..].to_string();
            }
            "--control-port" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --control-port 端口")?;
                opts.control_port = v.parse::<u16>().map_err(|_| "无效的 --control-port")?;
            }
            "--max-restarts" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --max-restarts 数值")?;
                opts.max_restarts = v.parse::<u32>().map_err(|_| "无效的 --max-restarts")?;
            }
            "--worker-exe" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --worker-exe 路径")?;
                opts.worker_exe = Some(v.clone());
            }
            "--worker-arg" => {
                i += 1;
                let v = args.get(i).ok_or("缺少 --worker-arg 参数")?;
                opts.worker_args.push(v.clone());
            }
            "--" => {
                opts.worker_args.extend_from_slice(&args[i + 1..]);
                break;
            }
            other => {
                return Err(format!("未知参数: {other}"));
            }
        }
        i += 1;
    }
    Ok(opts)
}

fn print_help() {
    println!(
        "qqbot_core v{APP_VERSION} — Native Rust Core Supervisor & Diagnostics\n\
         \n\
         用法:\n\
         \tqqbot_core [--home DIR] [--config FILE] [模式]\n\
         \n\
         模式:\n\
         \t--supervise             默认：启动带故障隔离、退避重启与本地控制面的守护内核\n\
         \t--check                 快速配置与健康规则检查\n\
         \t--doctor [--json]       完整内核/UI/日志/SQLite/锁/发行包体检\n\
         \t--hygiene [--prune-old-releases --yes]\n\
         \t                        分析或安全清理旧版 626MB PyInstaller 发行包（保留当前+最新备份）\n\
         \t--clean-locks           安全清理已失活进程残留的 webchat 锁文件\n\
         \t--self-test             运行控制面与锁清理自检\n\
         \t--version, -V           显示统一版本号\n"
    );
}

#[tokio::main]
async fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    let opts = match parse_args(&args) {
        Ok(o) => o,
        Err(msg) => {
            eprintln!("{}", json!({"ok": false, "error": msg}));
            std::process::exit(2);
        }
    };

    match opts.mode {
        RunMode::Version => {
            if opts.json_output {
                println!(
                    "{}",
                    serde_json::to_string(&version_info()).unwrap_or_default()
                );
            } else {
                println!("{APP_VERSION}");
            }
        }
        RunMode::Help => print_help(),
        RunMode::Check => {
            let home = canonicalize_clean(&opts.home);
            let cfg_path = resolve_config_path(&home, &opts.config_file);
            match config::load_cached(&cfg_path) {
                Ok(snap) => {
                    let issues = snap.health_issues(&home);
                    let out = json!({
                        "ok": true,
                        "version": APP_VERSION,
                        "runtime": "rust",
                        "bot_mode": snap.bot_mode,
                        "model_backend": snap.model_backend,
                        "config_sha256": snap.sha256,
                        "issues": issues,
                    });
                    println!("{}", serde_json::to_string_pretty(&out).unwrap_or_default());
                }
                Err(err) => {
                    eprintln!("{}", json!({"ok": false, "error": err.to_string()}));
                    std::process::exit(1);
                }
            }
        }
        RunMode::Doctor => {
            let home = canonicalize_clean(&opts.home);
            let cfg_path = resolve_config_path(&home, &opts.config_file);
            let (snap, config_error) = match config::load_cached(&cfg_path) {
                Ok(a) => ((*a).clone(), None),
                Err(e) => (ConfigSnapshot::default(), Some(e.to_string())),
            };
            let rep = build_doctor_json(&home, &cfg_path, &snap, config_error.as_deref());
            if opts.json_output {
                println!("{}", serde_json::to_string(&rep).unwrap_or_default());
            } else {
                println!("{}", serde_json::to_string_pretty(&rep).unwrap_or_default());
            }
        }
        RunMode::Hygiene => {
            let home = canonicalize_clean(&opts.home);
            if opts.prune_flag && opts.confirm_yes {
                let res = hygiene::prune_old_releases(&home, true);
                println!("{}", serde_json::to_string_pretty(&res).unwrap_or_default());
            } else if opts.prune_flag {
                let mut res = hygiene::prune_old_releases(&home, false);
                res.failed.push(
                    "需要同时指定 --prune-old-releases 与 --yes 才执行实际删除（当前为 dry-run）。"
                        .to_string(),
                );
                eprintln!("{}", serde_json::to_string_pretty(&res).unwrap_or_default());
                std::process::exit(2);
            } else {
                let rep = hygiene::inspect_hygiene(&home);
                println!("{}", serde_json::to_string_pretty(&rep).unwrap_or_default());
            }
        }
        RunMode::CleanLocks => {
            let home = canonicalize_clean(&opts.home);
            let res = lifecycle::inspect_webchat_locks(&home.join("data"), true);
            println!("{}", serde_json::to_string_pretty(&res).unwrap_or_default());
        }
        RunMode::SelfTest => match run_self_test().await {
            Ok(val) => {
                let ok = val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false);
                println!("{}", serde_json::to_string_pretty(&val).unwrap_or_default());
                if !ok {
                    std::process::exit(1);
                }
            }
            Err(err) => {
                eprintln!("{}", json!({"ok": false, "error": err.to_string()}));
                std::process::exit(1);
            }
        },
        RunMode::Supervise => match run_supervisor(opts).await {
            Ok(code) => std::process::exit(code),
            Err(err) => {
                logging::error("qqbot_core", &err.to_string());
                logging::flush();
                eprintln!("{}", json!({"ok": false, "error": err.to_string()}));
                std::process::exit(1);
            }
        },
    }
}
