//! Shared diagnostics / doctor report collector across Daemon, CLI, MCP, and Studio.

use crate::config::{self, ConfigHealthIssue, ConfigSnapshot};
use crate::hygiene::{self, HygieneReport};
use crate::lifecycle::{self, LockFileStatus};
use crate::logging::{self, FaultReport};
use crate::storage::{self, DatabaseHealth};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DoctorReport {
    pub home: String,
    pub config_path: String,
    pub config_error: Option<String>,
    pub snapshot: ConfigSnapshot,
    pub config_issues: Vec<ConfigHealthIssue>,
    pub faults: FaultReport,
    pub locks: Vec<LockFileStatus>,
    pub databases: Vec<DatabaseHealth>,
    pub hygiene: HygieneReport,
    pub db_errors: usize,
    pub config_errors: usize,
    pub stale_locks: usize,
}

impl DoctorReport {
    /// Strict health check: fails on any `config_error`, DB integrity error, or non-empty `config_issues`.
    pub fn is_healthy_strict(&self) -> bool {
        self.config_error.is_none() && self.db_errors == 0 && self.config_issues.is_empty()
    }

    /// Error-level health check: fails on `config_error`, DB integrity error, or severity `"error"` issues.
    pub fn is_healthy_errors_only(&self) -> bool {
        self.config_error.is_none() && self.db_errors == 0 && self.config_errors == 0
    }

    /// Formats the canonical CLI / MCP `doctor` JSON payload.
    pub fn to_cli_json(&self) -> Value {
        json!({
            "ok": self.is_healthy_strict(),
            "version": crate::version_info(),
            "home": self.home,
            "config_error": self.config_error,
            "config_issues": self.config_issues,
            "faults": self.faults,
            "locks": self.locks,
            "databases": self.databases,
            "hygiene": self.hygiene,
        })
    }
}

/// Collects a full workspace diagnostics snapshot from `home` and `cfg_path`.
pub fn collect_doctor_report(home: &Path, cfg_path: &Path) -> DoctorReport {
    let (snapshot, config_error) = match config::load_cached(cfg_path) {
        Ok(s) => ((*s).clone(), None),
        Err(e) => (ConfigSnapshot::default(), Some(e.to_string())),
    };
    collect_doctor_report_with_config(home, cfg_path, snapshot, config_error)
}

/// Collects a diagnostics snapshot using an already-resolved `ConfigSnapshot`.
pub fn collect_doctor_report_with_config(
    home: &Path,
    cfg_path: &Path,
    snapshot: ConfigSnapshot,
    config_error: Option<String>,
) -> DoctorReport {
    let config_issues = snapshot.health_issues(home);
    let data_dir = home.join("data");
    let locks = lifecycle::inspect_webchat_locks(&data_dir, false);
    let faults = logging::analyze_logs(&data_dir.join("logs"));
    let databases = storage::inspect_all_dbs(home);
    let hygiene = hygiene::inspect_hygiene(home);
    let db_errors = databases
        .iter()
        .filter(|d| d.exists && !d.integrity_ok)
        .count();
    let config_errors = config_issues
        .iter()
        .filter(|i| i.severity == "error")
        .count();
    let stale_locks = locks.iter().filter(|l| l.stale).count();

    DoctorReport {
        home: crate::canonicalize_clean(home).display().to_string(),
        config_path: cfg_path.display().to_string(),
        config_error,
        snapshot,
        config_issues,
        faults,
        locks,
        databases,
        hygiene,
        db_errors,
        config_errors,
        stale_locks,
    }
}
