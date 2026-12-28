//! Pure-Rust non-blocking backend worker for QQBot Studio.
//!
//! Directly consumes `qqbot-core` (config cache, doctor, hygiene, lifecycle,
//! logging, SQLite WAL storage, loopback HTTP/TCP probing) and communicates
//! with the egui UI thread over bounded channels so the UI frame loop never
//! stalls on disk I/O, SQLite queries, or subprocess management.

pub mod daemon;
pub mod snapshot;
pub mod yaml;

pub use daemon::{spawn_core_daemon, stop_core_daemon};
pub use snapshot::{clean_stale_locks, collect_snapshot, run_smoke, select_best_log_file};
pub use yaml::{restore_backup, validate_yaml_text, write_text_atomic};

use qqbot_core::config::{self, ConfigHealthIssue, ConfigSnapshot};
use qqbot_core::doctor::DoctorReport;
use qqbot_core::hygiene::{self, HygieneReport, PruneResult};
use qqbot_core::lifecycle::LockFileStatus;
use qqbot_core::logging::{self, FaultReport};
use qqbot_core::personas::{self, PersonaEdit, PersonasDetailedSnapshot, PersonasSnapshot};
use qqbot_core::storage::{self, DatabaseHealth};
use qqbot_core::yaml_edit::{self, YamlPatch};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::thread;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ThemeMode {
    Light,
    Dark,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum AccentColor {
    Blue,
    Green,
    Violet,
    Slate,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct StudioPrefs {
    #[serde(default = "default_theme")]
    pub theme: ThemeMode,
    #[serde(default = "default_accent")]
    pub accent: AccentColor,
    #[serde(default = "default_font_scale")]
    pub font_scale: f32,
    #[serde(default = "default_auto_refresh_secs")]
    pub auto_refresh_secs: u64,
}

fn default_theme() -> ThemeMode {
    ThemeMode::Dark
}

fn default_accent() -> AccentColor {
    AccentColor::Blue
}

fn default_font_scale() -> f32 {
    1.05
}

fn default_auto_refresh_secs() -> u64 {
    5
}

impl Default for StudioPrefs {
    fn default() -> Self {
        Self {
            theme: default_theme(),
            accent: default_accent(),
            font_scale: default_font_scale(),
            auto_refresh_secs: default_auto_refresh_secs(),
        }
    }
}

impl StudioPrefs {
    pub fn validated(mut self) -> Result<Self, String> {
        if !self.font_scale.is_finite() || !(0.85..=1.35).contains(&self.font_scale) {
            return Err("字体缩放必须在 0.85 到 1.35 之间。".to_string());
        }
        self.font_scale = (self.font_scale * 100.0).round() / 100.0;
        if !(2..=60).contains(&self.auto_refresh_secs) {
            return Err("自动刷新间隔必须在 2 到 60 秒之间。".to_string());
        }
        Ok(self)
    }

    pub fn load(path: &Path) -> Self {
        let Ok(raw) = fs::read_to_string(path) else {
            return Self::default();
        };
        serde_json::from_str::<Self>(&raw)
            .ok()
            .and_then(|p| p.validated().ok())
            .unwrap_or_default()
    }

    pub fn save(&self, path: &Path) -> Result<Self, String> {
        let clean = self.clone().validated()?;
        let body = serde_json::to_string_pretty(&clean).map_err(|e| e.to_string())?;
        write_text_atomic(path, &body, false)?;
        Ok(clean)
    }
}

#[derive(Debug, Clone, Default)]
pub struct CoreStatus {
    pub running: bool,
    pub pid: Option<u32>,
    pub runtime: String,
    pub control_port: Option<u16>,
    pub napcat_open: bool,
    pub ws_port: u16,
    pub uptime_secs: Option<u64>,
    pub worker_pid: Option<u32>,
    pub worker_restarts: Option<u32>,
    pub worker_state: Option<String>,
    pub last_exit: Option<String>,
}

#[derive(Debug, Clone)]
pub struct DashboardSnapshot {
    pub config: ConfigSnapshot,
    pub config_error: Option<String>,
    pub config_issues: Vec<ConfigHealthIssue>,
    pub config_has_backup: bool,
    pub personas_has_backup: bool,
    pub personas: PersonasSnapshot,
    pub personas_detailed: PersonasDetailedSnapshot,
    pub core: CoreStatus,
    pub doctor: DoctorReport,
    pub hygiene: HygieneReport,
    pub databases: Vec<DatabaseHealth>,
    pub faults: FaultReport,
    pub locks: Vec<LockFileStatus>,
    pub log_files: Vec<String>,
    pub refreshed_at: String,
}

#[derive(Debug, Clone)]
pub struct TablePreviewData {
    pub db_path: String,
    pub table: String,
    pub rows: Vec<Value>,
}

#[derive(Debug, Clone)]
pub enum WorkerCmd {
    Refresh,
    StartCore,
    StopCore,
    RestartCore,
    SaveConfig(String),
    SaveConfigPatches(Vec<YamlPatch>),
    SavePersonas(String),
    SwitchPersona(String),
    UpsertPersona {
        original_name: Option<String>,
        edit: PersonaEdit,
    },
    DeletePersona(String),
    RestoreConfigBackup,
    RestorePersonasBackup,
    LoadConfigText,
    LoadPersonasText,
    LoadLogTail {
        filename: String,
        max_bytes: usize,
    },
    LoadTablePreview {
        db_path: PathBuf,
        table: String,
        limit: usize,
    },
    PruneReleases {
        apply: bool,
    },
    CleanStaleLocks,
    SavePrefs(StudioPrefs),
    Shutdown,
}

#[derive(Debug, Clone)]
pub enum WorkerEvent {
    Snapshot(Box<DashboardSnapshot>),
    ConfigText(Result<String, String>),
    ConfigSaved(Result<String, String>),
    PersonasText(Result<String, String>),
    PersonasSaved(Result<String, String>),
    LogTail {
        filename: String,
        content: Result<String, String>,
    },
    TablePreview(Result<TablePreviewData, String>),
    PruneDone(PruneResult),
    CoreActionDone,
    Toast {
        ok: bool,
        message: String,
    },
}

pub struct BackendWorker {
    tx: mpsc::SyncSender<WorkerCmd>,
    rx: mpsc::Receiver<WorkerEvent>,
}

impl BackendWorker {
    pub fn spawn(home: PathBuf, ctx: egui::Context) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::sync_channel::<WorkerCmd>(64);
        let (evt_tx, evt_rx) = mpsc::channel::<WorkerEvent>();

        let _ = thread::Builder::new()
            .name("qqbot-studio-worker".to_string())
            .spawn(move || {
                let config_path = home.join("config.yaml");
                let personas_path = home.join("personas.yaml");
                let prefs_path = home.join("data/studio/appearance.json");
                let send = |ev: WorkerEvent| {
                    let _ = evt_tx.send(ev);
                    ctx.request_repaint();
                };

                while let Ok(cmd) = cmd_rx.recv() {
                    match cmd {
                        WorkerCmd::Shutdown => break,
                        WorkerCmd::Refresh => {
                            let snap = collect_snapshot(&home, &config_path);
                            send(WorkerEvent::Snapshot(Box::new(snap)));
                        }
                        WorkerCmd::StartCore => {
                            match spawn_core_daemon(&home, &config_path) {
                                Ok(info) => {
                                    let pid = info
                                        .get("pid")
                                        .and_then(|v| v.as_u64())
                                        .map(|p| p.to_string())
                                        .unwrap_or_else(|| "-".to_string());
                                    send(WorkerEvent::Toast {
                                        ok: true,
                                        message: format!("核心服务已启动 (PID: {pid})"),
                                    });
                                    send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                        &home,
                                        &config_path,
                                    ))));
                                }
                                Err(err) => send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                }),
                            }
                            send(WorkerEvent::CoreActionDone);
                        }
                        WorkerCmd::StopCore => {
                            let res = stop_core_daemon(&home, true);
                            let stopped = res
                                .get("stopped")
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false);
                            let msg = if stopped {
                                "核心服务已停止。".to_string()
                            } else {
                                match res.get("reason").and_then(|v| v.as_str()) {
                                    Some("no_active_core_process") | None => {
                                        "未检测到运行中的核心进程。".to_string()
                                    }
                                    Some(other) => other.to_string(),
                                }
                            };
                            send(WorkerEvent::Toast {
                                ok: stopped,
                                message: msg,
                            });
                            send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                &home,
                                &config_path,
                            ))));
                            send(WorkerEvent::CoreActionDone);
                        }
                        WorkerCmd::RestartCore => {
                            let _ = stop_core_daemon(&home, true);
                            match spawn_core_daemon(&home, &config_path) {
                                Ok(info) => {
                                    let pid = info
                                        .get("pid")
                                        .and_then(|v| v.as_u64())
                                        .map(|p| p.to_string())
                                        .unwrap_or_else(|| "-".to_string());
                                    send(WorkerEvent::Toast {
                                        ok: true,
                                        message: format!("核心服务已重启 (PID: {pid})"),
                                    });
                                }
                                Err(err) => send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                }),
                            }
                            send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                &home,
                                &config_path,
                            ))));
                            send(WorkerEvent::CoreActionDone);
                        }
                        WorkerCmd::LoadConfigText => {
                            let res = config::read_text_utf8_strip_bom(&config_path)
                                .map_err(|e| format!("读取 config.yaml 失败: {e}"));
                            send(WorkerEvent::ConfigText(res));
                        }
                        WorkerCmd::SaveConfig(text) => {
                            if let Err(err) = validate_yaml_text(&text, "config.yaml") {
                                send(WorkerEvent::ConfigSaved(Err(err.clone())));
                                send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                });
                            } else {
                                match write_text_atomic(&config_path, &text, true) {
                                    Ok(()) => {
                                        config::clear_cache();
                                        send(WorkerEvent::ConfigSaved(Ok(text)));
                                        send(WorkerEvent::Toast {
                                            ok: true,
                                            message: "config.yaml 已原子保存（并更新 .bak 备份）。"
                                                .to_string(),
                                        });
                                        send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                            &home,
                                            &config_path,
                                        ))));
                                    }
                                    Err(err) => {
                                        let msg = format!("保存 config.yaml 失败: {err}");
                                        send(WorkerEvent::ConfigSaved(Err(msg.clone())));
                                        send(WorkerEvent::Toast {
                                            ok: false,
                                            message: msg,
                                        });
                                    }
                                }
                            }
                        }
                        WorkerCmd::SaveConfigPatches(patches) => {
                            let patch_count = patches.len();
                            match config::read_text_utf8_strip_bom(&config_path) {
                                Err(e) => {
                                    let msg = format!("读取 config.yaml 失败: {e}");
                                    send(WorkerEvent::ConfigSaved(Err(msg.clone())));
                                    send(WorkerEvent::Toast {
                                        ok: false,
                                        message: msg,
                                    });
                                }
                                Ok(raw) => {
                                    let updated = yaml_edit::apply_yaml_patches(&raw, &patches);
                                    if let Err(err) = validate_yaml_text(&updated, "config.yaml") {
                                        send(WorkerEvent::ConfigSaved(Err(err.clone())));
                                        send(WorkerEvent::Toast {
                                            ok: false,
                                            message: err,
                                        });
                                    } else {
                                        match write_text_atomic(&config_path, &updated, true) {
                                            Ok(()) => {
                                                config::clear_cache();
                                                send(WorkerEvent::ConfigText(Ok(updated)));
                                                send(WorkerEvent::Toast {
                                                    ok: true,
                                                    message: format!(
                                                        "已保存 {patch_count} 项配置更改（保留注释与密钥，并更新 .bak 备份）。"
                                                    ),
                                                });
                                                send(WorkerEvent::Snapshot(Box::new(
                                                    collect_snapshot(&home, &config_path),
                                                )));
                                            }
                                            Err(err) => {
                                                let msg = format!("保存 config.yaml 失败: {err}");
                                                send(WorkerEvent::ConfigSaved(Err(msg.clone())));
                                                send(WorkerEvent::Toast {
                                                    ok: false,
                                                    message: msg,
                                                });
                                            }
                                        }
                                    }
                                }
                            }
                        }
                        WorkerCmd::UpsertPersona {
                            original_name,
                            edit,
                        } => {
                            let action_label = if original_name.is_some() {
                                "更新"
                            } else {
                                "创建"
                            };
                            let target_name = edit.name.trim().to_string();
                            match personas::upsert_persona(
                                &personas_path,
                                original_name.as_deref(),
                                &edit,
                            ) {
                                Ok(_) => {
                                    if let Ok(raw) = config::read_text_utf8_strip_bom(&personas_path)
                                    {
                                        send(WorkerEvent::PersonasText(Ok(raw)));
                                    }
                                    send(WorkerEvent::Toast {
                                        ok: true,
                                        message: format!(
                                            "已{action_label}人设「{target_name}」（已更新 .bak 备份）。"
                                        ),
                                    });
                                    send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                        &home,
                                        &config_path,
                                    ))));
                                }
                                Err(err) => send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                }),
                            }
                        }
                        WorkerCmd::DeletePersona(name) => {
                            match personas::delete_persona(&personas_path, &name) {
                                Ok(_) => {
                                    if let Ok(raw) = config::read_text_utf8_strip_bom(&personas_path)
                                    {
                                        send(WorkerEvent::PersonasText(Ok(raw)));
                                    }
                                    send(WorkerEvent::Toast {
                                        ok: true,
                                        message: format!("已删除人设「{name}」（已更新 .bak 备份）。"),
                                    });
                                    send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                        &home,
                                        &config_path,
                                    ))));
                                }
                                Err(err) => send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                }),
                            }
                        }
                        WorkerCmd::RestoreConfigBackup => match restore_backup(&config_path) {
                            Ok(restored) => {
                                config::clear_cache();
                                send(WorkerEvent::ConfigText(Ok(restored)));
                                send(WorkerEvent::Toast {
                                    ok: true,
                                    message: "已从 config.yaml.bak 恢复配置。".to_string(),
                                });
                                send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                    &home,
                                    &config_path,
                                ))));
                            }
                            Err(err) => send(WorkerEvent::Toast {
                                ok: false,
                                message: err,
                            }),
                        },
                        WorkerCmd::LoadPersonasText => {
                            let res = if personas_path.is_file() {
                                config::read_text_utf8_strip_bom(&personas_path)
                                    .map_err(|e| format!("读取 personas.yaml 失败: {e}"))
                            } else {
                                Ok("# personas.yaml 尚未创建\n".to_string())
                            };
                            send(WorkerEvent::PersonasText(res));
                        }
                        WorkerCmd::SavePersonas(text) => {
                            if let Err(err) = validate_yaml_text(&text, "personas.yaml") {
                                send(WorkerEvent::PersonasSaved(Err(err.clone())));
                                send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                });
                            } else {
                                match write_text_atomic(&personas_path, &text, true) {
                                    Ok(()) => {
                                        send(WorkerEvent::PersonasSaved(Ok(text)));
                                        send(WorkerEvent::Toast {
                                            ok: true,
                                            message: "personas.yaml 已原子保存（并更新 .bak 备份）。"
                                                .to_string(),
                                        });
                                        send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                            &home,
                                            &config_path,
                                        ))));
                                    }
                                    Err(err) => {
                                        let msg = format!("保存 personas.yaml 失败: {err}");
                                        send(WorkerEvent::PersonasSaved(Err(msg.clone())));
                                        send(WorkerEvent::Toast {
                                            ok: false,
                                            message: msg,
                                        });
                                    }
                                }
                            }
                        }
                        WorkerCmd::RestorePersonasBackup => match restore_backup(&personas_path) {
                            Ok(restored) => {
                                send(WorkerEvent::PersonasText(Ok(restored)));
                                send(WorkerEvent::Toast {
                                    ok: true,
                                    message: "已从 personas.yaml.bak 恢复人设。".to_string(),
                                });
                                send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                    &home,
                                    &config_path,
                                ))));
                            }
                            Err(err) => send(WorkerEvent::Toast {
                                ok: false,
                                message: err,
                            }),
                        },
                        WorkerCmd::LoadLogTail {
                            filename,
                            max_bytes,
                        } => {
                            let safe_name = Path::new(&filename)
                                .file_name()
                                .and_then(|n| n.to_str())
                                .unwrap_or("core_runtime.log");
                            let target = home.join("data/logs").join(safe_name);
                            let content = if target.is_file() {
                                logging::read_tail_utf8(&target, max_bytes)
                                    .map_err(|e| format!("读取日志失败: {e}"))
                            } else {
                                Ok("(日志文件尚不存在)".to_string())
                            };
                            send(WorkerEvent::LogTail { filename, content });
                        }
                        WorkerCmd::LoadTablePreview {
                            db_path,
                            table,
                            limit,
                        } => {
                            let res = storage::read_table_preview(&db_path, &table, None, limit)
                                .map(|rows| TablePreviewData {
                                    db_path: db_path.display().to_string(),
                                    table,
                                    rows,
                                })
                                .map_err(|e| format!("读取数据表失败: {e}"));
                            send(WorkerEvent::TablePreview(res));
                        }
                        WorkerCmd::PruneReleases { apply } => {
                            let result = hygiene::prune_old_releases(&home, apply);
                            let msg = if apply {
                                format!(
                                    "清理完成：移除 {} 个历史包，释放 {:.2} MB。",
                                    result.removed.len(),
                                    result.bytes_reclaimed as f64 / (1024.0 * 1024.0)
                                )
                            } else {
                                format!(
                                    "预演完成：发现 {} 个可清理历史包，预计释放 {:.2} MB。",
                                    result.candidates.len(),
                                    result.bytes_reclaimed as f64 / (1024.0 * 1024.0)
                                )
                            };
                            send(WorkerEvent::PruneDone(result));
                            send(WorkerEvent::Toast {
                                ok: true,
                                message: msg,
                            });
                            if apply {
                                send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                    &home,
                                    &config_path,
                                ))));
                            }
                        }
                        WorkerCmd::CleanStaleLocks => {
                            let locks = clean_stale_locks(&home);
                            let cleaned = locks.iter().filter(|l| l.removed).count();
                            send(WorkerEvent::Toast {
                                ok: true,
                                message: format!("已清理 {cleaned} 个过期锁文件。"),
                            });
                            send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                &home,
                                &config_path,
                            ))));
                        }
                        WorkerCmd::SavePrefs(prefs) => match prefs.save(&prefs_path) {
                            Ok(_) => send(WorkerEvent::Toast {
                                ok: true,
                                message: "外观偏好已保存。".to_string(),
                            }),
                            Err(err) => send(WorkerEvent::Toast {
                                ok: false,
                                message: err,
                            }),
                        },
                        WorkerCmd::SwitchPersona(target) => {
                            match personas::set_active_persona(&home, &target) {
                                Ok(updated) => {
                                    send(WorkerEvent::Toast {
                                        ok: true,
                                        message: format!("已切换当前人设为：【{}】", updated.active),
                                    });
                                    let p_path = home.join("personas.yaml");
                                    if let Ok(raw) = config::read_text_utf8_strip_bom(&p_path) {
                                        send(WorkerEvent::PersonasText(Ok(raw)));
                                    }
                                    send(WorkerEvent::Snapshot(Box::new(collect_snapshot(
                                        &home,
                                        &config_path,
                                    ))));
                                }
                                Err(err) => send(WorkerEvent::Toast {
                                    ok: false,
                                    message: err,
                                }),
                            }
                        }
                    }
                }
            });

        Self {
            tx: cmd_tx,
            rx: evt_rx,
        }
    }

    pub fn send(&self, cmd: WorkerCmd) {
        let _ = self.tx.try_send(cmd);
    }

    pub fn drain(&self) -> Vec<WorkerEvent> {
        let mut out = Vec::new();
        while let Ok(ev) = self.rx.try_recv() {
            out.push(ev);
        }
        out
    }
}

impl Drop for BackendWorker {
    fn drop(&mut self) {
        let _ = self.tx.try_send(WorkerCmd::Shutdown);
    }
}

#[cfg(test)]
mod tests {
    use super::daemon::has_live_rust_control_plane;
    use super::snapshot::list_log_files;
    use super::*;
    use qqbot_core::lifecycle;
    use serde_json::json;
    use std::env;

    fn temp_dir(prefix: &str) -> PathBuf {
        let dir = env::temp_dir().join(format!(
            "qqbot-studio-egui-{prefix}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        fs::create_dir_all(&dir).expect("create temp dir");
        dir
    }

    #[test]
    fn preferences_roundtrip_and_validation() {
        let dir = temp_dir("prefs");
        let path = dir.join("data/studio/appearance.json");
        let prefs = StudioPrefs {
            theme: ThemeMode::Light,
            accent: AccentColor::Green,
            font_scale: 1.15,
            auto_refresh_secs: 10,
        };
        let saved = prefs.save(&path).expect("save valid prefs");
        assert_eq!(saved.theme, ThemeMode::Light);
        assert_eq!(saved.accent, AccentColor::Green);
        assert!((saved.font_scale - 1.15).abs() < 1e-4);

        let loaded = StudioPrefs::load(&path);
        assert_eq!(loaded.theme, ThemeMode::Light);
        assert_eq!(loaded.auto_refresh_secs, 10);

        let bad_scale = StudioPrefs {
            font_scale: 2.5,
            ..StudioPrefs::default()
        };
        assert!(bad_scale.save(&path).is_err());

        let bad_refresh = StudioPrefs {
            auto_refresh_secs: 0,
            ..StudioPrefs::default()
        };
        assert!(bad_refresh.save(&path).is_err());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn write_text_atomic_creates_backup_and_preserves_utf8() {
        let dir = temp_dir("atomic");
        let cfg = dir.join("config.yaml");
        fs::write(&cfg, "bot:\n  mode: official\n").expect("seed");
        write_text_atomic(&cfg, "bot:\n  mode: onebot\n# 中文注释\n", true).expect("save");
        let after = fs::read_to_string(&cfg).expect("read");
        assert!(after.contains("onebot"));
        assert!(after.contains("中文注释"));
        let bak = fs::read_to_string(dir.join("config.yaml.bak")).expect("bak");
        assert!(bak.contains("official"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn control_plane_rejects_mismatched_and_missing_create_time() {
        let dir = temp_dir("ctrl");
        let data = dir.join("data");
        fs::create_dir_all(&data).expect("data dir");
        let pid = std::process::id();

        fs::write(
            data.join("rust_core_control.json"),
            json!({"pid": pid, "create_time": 12345.0, "port": 49999, "token": "abc"}).to_string(),
        )
        .expect("write");
        assert!(has_live_rust_control_plane(&dir).is_none());

        let ct = lifecycle::process_create_time_unix(pid).unwrap_or(0.0);
        if cfg!(windows) {
            assert!(ct > 0.0);
        }
        fs::write(
            data.join("rust_core_control.json"),
            json!({"pid": pid, "create_time": ct, "port": 49999, "token": "abc"}).to_string(),
        )
        .expect("write live");
        assert!(has_live_rust_control_plane(&dir).is_some());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn smoke_report_succeeds_without_webview_or_python_sidecar() {
        let dir = temp_dir("smoke");
        fs::write(
            dir.join("config.yaml"),
            "bot:\n  mode: onebot\nmodel_backend:\n  backend: agy_cli\n",
        )
        .expect("cfg");
        let rep = run_smoke(&dir);
        assert_eq!(rep.get("ok").and_then(|v| v.as_bool()), Some(true));
        assert_eq!(rep.get("engine").and_then(|v| v.as_str()), Some("rust-egui"));
        assert_eq!(rep.get("bot_mode").and_then(|v| v.as_str()), Some("onebot"));
        assert_eq!(
            rep.get("model_backend").and_then(|v| v.as_str()),
            Some("agy_cli")
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn stop_core_daemon_reports_stopped_when_no_process_exists() {
        let dir = temp_dir("stop-idle");
        let res = stop_core_daemon(&dir, false);
        assert_eq!(res.get("running").and_then(|v| v.as_bool()), Some(false));
        assert_eq!(res.get("stopped").and_then(|v| v.as_bool()), Some(false));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn list_log_files_returns_sorted_regular_files_only() {
        let dir = temp_dir("logs");
        let logs = dir.join("data/logs");
        fs::create_dir_all(logs.join("nested_dir")).expect("mkdir");
        fs::write(logs.join("z.log"), "z").expect("z");
        fs::write(logs.join("a.log"), "a").expect("a");
        let items = list_log_files(&dir);
        assert_eq!(items, vec!["a.log".to_string(), "z.log".to_string()]);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn clean_stale_locks_removes_dead_lock_inside_data_dir() {
        let dir = temp_dir("locks");
        let data = dir.join("data");
        fs::create_dir_all(&data).expect("mkdir");
        let stale_lock = data.join("runtime.sqlite3.webchat-dead.json.lock");
        fs::write(
            &stale_lock,
            format!("\n{}", json!({"pid": 999_999_999u32, "namespace": "test"})),
        )
        .expect("write lock");
        assert!(stale_lock.is_file());

        let results = clean_stale_locks(&dir);
        assert_eq!(results.len(), 1);
        assert!(results[0].stale);
        assert!(results[0].removed);
        assert!(!stale_lock.exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn validate_yaml_and_restore_backup_work_for_extensionless_and_yaml_files() {
        assert!(validate_yaml_text("   \n  ", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n\tmode: onebot\n", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n  mode: onebot\n\0", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n  mode: onebot\x07\n", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n  mode: \"onebot\n", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n  mode: 'onebot\n", "config.yaml").is_err());
        assert!(validate_yaml_text("bot:\n  mode: onebot\n", "config.yaml").is_ok());
        // Unquoted apostrophes, block scalars, and inline hex colors must pass.
        assert!(validate_yaml_text(
            "note: don't panic\ncolor: #ff00aa\nprompt: |\n  \"unclosed inside block is fine\n",
            "personas.yaml"
        )
        .is_ok());

        let dir = temp_dir("restore");
        let cfg = dir.join("config.yaml");
        fs::write(&cfg, "bot:\n  mode: official\n").expect("seed");
        assert!(!collect_snapshot(&dir, &cfg).config_has_backup);
        write_text_atomic(&cfg, "bot:\n  mode: onebot\n", true).expect("update");
        assert!(collect_snapshot(&dir, &cfg).config_has_backup);
        let restored = restore_backup(&cfg).expect("restore");
        assert!(restored.contains("official"));
        assert!(fs::read_to_string(&cfg).expect("read").contains("official"));

        // Extensionless file atomic write works without colliding with target path.
        let plain = dir.join("PLAINFILE");
        write_text_atomic(&plain, "hello", false).expect("plain write");
        assert_eq!(fs::read_to_string(&plain).expect("read plain"), "hello");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn select_best_log_file_prefers_existing_then_core_runtime() {
        let files = vec!["a.log".to_string(), "core_runtime.log".to_string()];
        assert_eq!(select_best_log_file("a.log", &files), "a.log");
        assert_eq!(select_best_log_file("missing.log", &files), "core_runtime.log");
        assert_eq!(
            select_best_log_file("missing.log", &["other.log".to_string()]),
            "other.log"
        );
        assert_eq!(select_best_log_file("", &[]), "core_runtime.log");
    }
}
