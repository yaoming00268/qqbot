//! Dashboard snapshot collection, log selection, stale lock cleanup, and smoke checks.

use chrono::Local;
use qqbot_core::config::{self, ConfigSnapshot};
use qqbot_core::doctor;
use qqbot_core::lifecycle::{self, LockFileStatus};
use qqbot_core::net;
use qqbot_core::personas::{self, PersonasSnapshot};
use qqbot_core::{fallback_models_studio_json, APP_VERSION, STUDIO_VERSION};
use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::time::Duration;

use super::daemon::{has_live_rust_control_plane, query_control_plane_status};
use super::yaml::backup_path_for;
use super::{CoreStatus, DashboardSnapshot, StudioPrefs};

pub fn clean_stale_locks(home: &Path) -> Vec<LockFileStatus> {
    lifecycle::inspect_webchat_locks(&home.join("data"), true)
}

/// Picks the best available log filename while preserving a valid current selection.
pub fn select_best_log_file(current: &str, available: &[String]) -> String {
    if !current.is_empty() && available.iter().any(|f| f == current) {
        return current.to_string();
    }
    for preferred in ["core_runtime.log", "bot.log", "core_boot_stderr.log"] {
        if available.iter().any(|f| f == preferred) {
            return preferred.to_string();
        }
    }
    available
        .first()
        .cloned()
        .unwrap_or_else(|| "core_runtime.log".to_string())
}

pub fn list_log_files(home: &Path) -> Vec<String> {
    let dir = home.join("data/logs");
    let Ok(rd) = fs::read_dir(&dir) else {
        return Vec::new();
    };
    let mut items: Vec<String> = rd
        .flatten()
        .filter_map(|e| {
            let p = e.path();
            if p.is_file() {
                p.file_name().and_then(|n| n.to_str()).map(|s| s.to_string())
            } else {
                None
            }
        })
        .collect();
    items.sort();
    items
}

pub fn collect_snapshot(home: &Path, config_path: &Path) -> DashboardSnapshot {
    let (cfg, config_error) = match config::load_cached(config_path) {
        Ok(arc) => ((*arc).clone(), None),
        Err(err) => (ConfigSnapshot::default(), Some(err.to_string())),
    };
    let doctor =
        doctor::collect_doctor_report_with_config(home, config_path, cfg.clone(), config_error.clone());
    let pid_rec = lifecycle::read_core_pid(home);
    let ctrl = has_live_rust_control_plane(home);
    let running = pid_rec
        .as_ref()
        .map(lifecycle::is_pid_record_alive)
        .unwrap_or(false)
        || ctrl.is_some();
    let pid = pid_rec
        .as_ref()
        .filter(|r| lifecycle::is_pid_record_alive(r))
        .map(|r| r.pid)
        .or_else(|| ctrl.as_ref().map(|c| c.0));
    let runtime = pid_rec
        .as_ref()
        .map(|r| r.runtime.clone())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| {
            if ctrl.is_some() {
                "rust-supervisor".to_string()
            } else if running {
                "python-core".to_string()
            } else {
                "stopped".to_string()
            }
        });
    let (ws_host, ws_port) = net::parse_endpoint_host_port(&cfg.onebot_ws_url, 3001);
    let napcat_open = net::probe_tcp_blocking(&ws_host, ws_port, Duration::from_millis(120));

    let ctrl_telemetry = ctrl
        .as_ref()
        .and_then(|(_, _, port, token)| query_control_plane_status(*port, token));
    let uptime_secs = ctrl_telemetry
        .as_ref()
        .and_then(|v| v.get("uptime_secs").and_then(|x| x.as_u64()));
    let worker_pid = ctrl_telemetry
        .as_ref()
        .and_then(|v| v.get("worker_pid").and_then(|x| x.as_u64()))
        .filter(|&p| p > 0)
        .map(|p| p as u32);
    let worker_restarts = ctrl_telemetry
        .as_ref()
        .and_then(|v| v.get("worker_restarts").and_then(|x| x.as_u64()))
        .map(|r| r as u32);
    let worker_state = ctrl_telemetry
        .as_ref()
        .and_then(|v| v.get("worker_state").and_then(|x| x.as_str()))
        .filter(|s| !s.is_empty())
        .map(str::to_string);
    let last_exit = ctrl_telemetry
        .as_ref()
        .and_then(|v| v.get("last_exit").and_then(|x| x.as_str()))
        .filter(|s| !s.is_empty())
        .map(str::to_string);

    let core = CoreStatus {
        running,
        pid,
        runtime,
        control_port: ctrl.map(|c| c.2),
        napcat_open,
        ws_port,
        uptime_secs,
        worker_pid,
        worker_restarts,
        worker_state,
        last_exit,
    };

    let personas_snap = personas::load_personas(home).unwrap_or(PersonasSnapshot {
        active: String::new(),
        presets: Vec::new(),
    });
    let personas_detailed = personas::load_personas_detailed(home);
    DashboardSnapshot {
        config_issues: doctor.config_issues.clone(),
        config_has_backup: backup_path_for(config_path).is_file(),
        personas_has_backup: backup_path_for(&home.join("personas.yaml")).is_file(),
        personas: personas_snap,
        personas_detailed,
        hygiene: doctor.hygiene.clone(),
        databases: doctor.databases.clone(),
        faults: doctor.faults.clone(),
        locks: doctor.locks.clone(),
        config: cfg,
        config_error,
        core,
        doctor,
        log_files: list_log_files(home),
        refreshed_at: Local::now().format("%H:%M:%S").to_string(),
    }
}

/// Runs headless smoke verification for CI and CLI `--smoke` / `--check`.
pub fn run_smoke(home: &Path) -> Value {
    let config_path = home.join("config.yaml");
    let snap = collect_snapshot(home, &config_path);
    let models = fallback_models_studio_json();
    let model_count = models.as_array().map(|a| a.len()).unwrap_or(0);
    let cjk_font = crate::fonts::discover_cjk_font().map(|p| p.display().to_string());
    let prefs_ok = StudioPrefs::default().validated().is_ok();
    let ok = prefs_ok && model_count > 0;

    json!({
        "ok": ok,
        "engine": "rust-egui",
        "studio_version": STUDIO_VERSION,
        "app_version": APP_VERSION,
        "home": home.display().to_string(),
        "config_exists": config_path.is_file(),
        "config_error": snap.config_error,
        "bot_mode": snap.config.bot_mode,
        "model_backend": snap.config.model_backend,
        "config_issues": snap.config_issues.len(),
        "databases": snap.databases.len(),
        "db_errors": snap.doctor.db_errors,
        "model_catalog_count": model_count,
        "cjk_font": cjk_font,
        "core_running": snap.core.running,
    })
}

