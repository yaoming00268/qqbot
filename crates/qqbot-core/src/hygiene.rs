//! Release and artifact bloat analyzer with safe opt-in pruning.
//!
//! Protects `runtime/active-runtime.txt`'s active release plus the newest
//! backup release, and never touches `data/` or `tools/`.

use serde::{Deserialize, Serialize};
use std::fs;
use std::path::Path;
use std::time::UNIX_EPOCH;
use walkdir::WalkDir;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ReleaseEntry {
    pub name: String,
    pub path: String,
    pub size_bytes: u64,
    pub size_mb: f64,
    pub modified_unix: u64,
    pub active: bool,
    pub protected_backup: bool,
    pub prunable: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HygieneReport {
    pub active_runtime_target: String,
    pub releases: Vec<ReleaseEntry>,
    pub total_releases_bytes: u64,
    pub reclaimable_release_bytes: u64,
    pub build_artifacts_bytes: u64,
    pub logs_bytes: u64,
    pub rust_release_bin_bytes: u64,
    pub total_releases_mb: f64,
    pub reclaimable_release_mb: f64,
    pub build_artifacts_mb: f64,
    pub logs_mb: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PruneResult {
    pub applied: bool,
    pub candidates: Vec<String>,
    pub removed: Vec<String>,
    pub failed: Vec<String>,
    pub bytes_reclaimed: u64,
}

/// Computes directory size recursively without following symlinks.
pub fn dir_size_bytes(path: &Path) -> u64 {
    if !path.exists() {
        return 0;
    }
    if path.is_file() {
        return fs::metadata(path).map(|m| m.len()).unwrap_or(0);
    }
    WalkDir::new(path)
        .follow_links(false)
        .into_iter()
        .filter_map(|e| e.ok())
        .filter(|e| e.file_type().is_file())
        .filter_map(|e| e.metadata().ok())
        .map(|m| m.len())
        .sum()
}

fn mb(bytes: u64) -> f64 {
    ((bytes as f64) / (1024.0 * 1024.0) * 10.0).round() / 10.0
}

fn read_active_runtime_name(home: &Path) -> (String, String) {
    let p = home.join("runtime/active-runtime.txt");
    let raw = fs::read_to_string(p).unwrap_or_default();
    let trimmed = raw.trim_start_matches('\u{feff}').trim().replace('\\', "/");
    let stripped = trimmed.trim_start_matches("./");
    let name = if let Some(rest) = stripped.strip_prefix("releases/") {
        rest.split('/').next().unwrap_or("")
    } else if !stripped.is_empty() && !stripped.contains('/') {
        stripped
    } else {
        ""
    }
    .to_string();
    (trimmed, name)
}

fn names_match(a: &str, b: &str) -> bool {
    if cfg!(windows) {
        a.eq_ignore_ascii_case(b)
    } else {
        a == b
    }
}

/// Inspects release/artifact bloat under `home` without deleting anything.
pub fn inspect_hygiene(home: &Path) -> HygieneReport {
    let (active_target, active_name) = read_active_runtime_name(home);
    let releases_dir = home.join("runtime/releases");
    let mut entries: Vec<ReleaseEntry> = Vec::new();

    if let Ok(rd) = fs::read_dir(&releases_dir) {
        for item in rd.flatten() {
            let p = item.path();
            if !p.is_dir() {
                continue;
            }
            let name = item.file_name().to_string_lossy().to_string();
            let size_bytes = dir_size_bytes(&p);
            let modified_unix = fs::metadata(&p)
                .ok()
                .and_then(|m| m.modified().ok())
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs())
                .unwrap_or(0);
            let active = !active_name.is_empty() && names_match(&name, &active_name);
            entries.push(ReleaseEntry {
                name,
                path: p.display().to_string(),
                size_bytes,
                size_mb: mb(size_bytes),
                modified_unix,
                active,
                protected_backup: false,
                prunable: false,
            });
        }
    }

    // Sort newest first; protect active release plus the newest non-active backup.
    entries.sort_by(|a, b| {
        b.modified_unix
            .cmp(&a.modified_unix)
            .then_with(|| b.name.cmp(&a.name))
    });
    let mut backup_kept = false;
    for e in &mut entries {
        if e.active {
            continue;
        }
        if !backup_kept {
            e.protected_backup = true;
            backup_kept = true;
        } else {
            e.prunable = true;
        }
    }

    let total_releases_bytes: u64 = entries.iter().map(|e| e.size_bytes).sum();
    let reclaimable_release_bytes: u64 = entries
        .iter()
        .filter(|e| e.prunable)
        .map(|e| e.size_bytes)
        .sum();
    let build_artifacts_bytes = dir_size_bytes(&home.join("build_artifacts"));
    let logs_bytes = dir_size_bytes(&home.join("data/logs"));
    let rust_release_bin_bytes = ["qqbot_core.exe", "qqbot_studio.exe", "qqbot_cli.exe"]
        .iter()
        .map(|bin| {
            fs::metadata(home.join("target/release").join(bin))
                .map(|m| m.len())
                .unwrap_or(0)
        })
        .sum();

    HygieneReport {
        active_runtime_target: active_target,
        releases: entries,
        total_releases_bytes,
        reclaimable_release_bytes,
        build_artifacts_bytes,
        logs_bytes,
        rust_release_bin_bytes,
        total_releases_mb: mb(total_releases_bytes),
        reclaimable_release_mb: mb(reclaimable_release_bytes),
        build_artifacts_mb: mb(build_artifacts_bytes),
        logs_mb: mb(logs_bytes),
    }
}

/// Prunes only obsolete `runtime/releases/*` directories when `apply` is true.
/// Active release and the most recent backup are always preserved.
pub fn prune_old_releases(home: &Path, apply: bool) -> PruneResult {
    let report = inspect_hygiene(home);
    let releases_root = fs::canonicalize(home.join("runtime/releases")).ok();
    let mut result = PruneResult {
        applied: apply,
        candidates: Vec::new(),
        removed: Vec::new(),
        failed: Vec::new(),
        bytes_reclaimed: 0,
    };

    for e in report.releases.into_iter().filter(|r| r.prunable) {
        result.candidates.push(e.name.clone());
        if !apply {
            continue;
        }
        let Some(root) = &releases_root else {
            result
                .failed
                .push(format!("{}: missing releases root", e.name));
            continue;
        };
        let target = Path::new(&e.path);
        let Ok(canon) = fs::canonicalize(target) else {
            result
                .failed
                .push(format!("{}: canonicalize failed", e.name));
            continue;
        };
        // Strict containment check so pruning can never escape runtime/releases.
        if canon.parent() != Some(root.as_path()) {
            result
                .failed
                .push(format!("{}: refused out-of-root path", e.name));
            continue;
        }
        match fs::remove_dir_all(&canon) {
            Ok(()) => {
                result.removed.push(e.name);
                result.bytes_reclaimed += e.size_bytes;
            }
            Err(err) => result.failed.push(format!("{}: {err}", e.name)),
        }
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hygiene_protects_active_and_newest_backup_release() {
        let dir = std::env::temp_dir().join(format!("qqbot_hyg_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("runtime/releases/r1")).unwrap();
        fs::create_dir_all(dir.join("runtime/releases/r2")).unwrap();
        fs::create_dir_all(dir.join("runtime/releases/r3")).unwrap();
        fs::write(dir.join("runtime/releases/r1/a.bin"), vec![1u8; 64]).unwrap();
        fs::write(dir.join("runtime/releases/r2/a.bin"), vec![2u8; 64]).unwrap();
        fs::write(dir.join("runtime/releases/r3/a.bin"), vec![3u8; 64]).unwrap();
        fs::write(
            dir.join("runtime/active-runtime.txt"),
            "releases/r2/QQBot\n",
        )
        .unwrap();

        let rep = inspect_hygiene(&dir);
        let active = rep.releases.iter().find(|r| r.name == "r2").unwrap();
        assert!(active.active);
        assert!(!active.prunable);
        assert_eq!(
            rep.releases.iter().filter(|r| r.protected_backup).count(),
            1
        );
        assert_eq!(rep.releases.iter().filter(|r| r.prunable).count(), 1);

        let dry = prune_old_releases(&dir, false);
        assert_eq!(dry.candidates.len(), 1);
        assert!(dry.removed.is_empty());

        let applied = prune_old_releases(&dir, true);
        assert_eq!(applied.removed.len(), 1);
        assert!(dir.join("runtime/releases/r2").is_dir());

        // Regression test: UTF-8 BOM in active-runtime.txt must still protect the active release.
        fs::write(
            dir.join("runtime/active-runtime.txt"),
            "\u{feff}releases/r2/QQBot\n",
        )
        .unwrap();
        let rep_bom = inspect_hygiene(&dir);
        let active_bom = rep_bom.releases.iter().find(|r| r.name == "r2").unwrap();
        assert!(active_bom.active);
        assert!(!active_bom.prunable);
        let _ = fs::remove_dir_all(&dir);
    }
}
