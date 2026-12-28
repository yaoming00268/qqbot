//! Unified Rust core library for QQBot v6.
//!
//! Provides crash-safe configuration caching, rotating diagnostics and fault-log
//! triage, PID/lockfile lifecycle guards, bundled SQLite WAL read/maintenance
//! helpers, outbound reply/memory guards, RFC 6455 OneBot v11 WebSocket & loopback
//! HTTP primitives, shared doctor/model catalog/Python discovery helpers, and
//! release/artifact hygiene inspection.

pub mod config;
pub mod doctor;
pub mod guard;
pub mod hygiene;
pub mod lifecycle;
pub mod logging;
pub mod net;
pub mod personas;
pub mod storage;
pub mod web_worker;
pub mod yaml_edit;

use serde::Serialize;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

/// Strips Windows verbatim prefixes (`\\?\`, `\\?\UNC\`) so paths stay compatible
/// with Python `Path.resolve()`, Chromium/Playwright, SQLite URIs, and Studio UI.
pub fn normalize_path(path: &Path) -> PathBuf {
    #[cfg(windows)]
    {
        let s = path.to_string_lossy();
        if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
            return PathBuf::from(format!(r"\\{rest}"));
        }
        if let Some(rest) = s.strip_prefix(r"\\?\") {
            return PathBuf::from(rest);
        }
    }
    path.to_path_buf()
}

/// Canonicalizes `path` when possible while stripping Windows verbatim prefixes.
pub fn canonicalize_clean(path: &Path) -> PathBuf {
    fs::canonicalize(path)
        .map(|p| normalize_path(&p))
        .unwrap_or_else(|_| normalize_path(path))
}

/// Returns the lowercase hexadecimal SHA-256 digest of `data`.
pub fn sha256_hex(data: &[u8]) -> String {
    hex::encode(Sha256::digest(data))
}

/// Generates `num_bytes` random bytes backed by OS CSPRNG (`BCryptGenRandom` on Windows, `/dev/urandom` on Unix).
pub fn crypto_random_bytes(num_bytes: usize) -> Vec<u8> {
    let len = num_bytes.max(1);
    let mut buf = vec![0u8; len];
    #[cfg(windows)]
    {
        use windows_sys::Win32::Security::Cryptography::{
            BCryptGenRandom, BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        };
        let status = unsafe {
            BCryptGenRandom(
                std::ptr::null_mut(),
                buf.as_mut_ptr(),
                buf.len() as u32,
                BCRYPT_USE_SYSTEM_PREFERRED_RNG,
            )
        };
        if status == 0 {
            return buf;
        }
    }
    #[cfg(not(windows))]
    {
        use std::io::Read;
        if let Ok(mut f) = fs::File::open("/dev/urandom") {
            if f.read_exact(&mut buf).is_ok() {
                return buf;
            }
        }
    }
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let mut out = Vec::with_capacity(len);
    let mut counter = 0u64;
    while out.len() < len {
        let mut hasher = Sha256::new();
        hasher.update(format!("{}-{}-{now}-{counter}", std::process::id(), len));
        hasher.update(&buf);
        out.extend_from_slice(&hasher.finalize());
        counter += 1;
    }
    out.truncate(len);
    out
}

/// Generates a hex-encoded random token backed by OS CSPRNG.
pub fn crypto_random_hex(num_bytes: usize) -> String {
    hex::encode(crypto_random_bytes(num_bytes.max(16)))
}

/// Constant-time string equality comparison for bearer tokens.
pub fn constant_time_eq(a: &str, b: &str) -> bool {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    if ab.len() != bb.len() {
        return false;
    }
    let mut diff = 0u8;
    for (x, y) in ab.iter().zip(bb.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

/// Percent-encodes a single URL path segment per RFC 3986 (unreserved: `A-Z a-z 0-9 - . _ ~`).
pub fn encode_path_segment(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for &b in input.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(b as char);
        } else {
            out.push('%');
            out.push(b"0123456789ABCDEF"[(b >> 4) as usize] as char);
            out.push(b"0123456789ABCDEF"[(b & 0x0F) as usize] as char);
        }
    }
    out
}

fn is_windows_apps_stub(path: &Path) -> bool {
    #[cfg(windows)]
    {
        let lower = path.to_string_lossy().to_ascii_lowercase();
        lower.contains(r"\microsoft\windowsapps\")
    }
    #[cfg(not(windows))]
    {
        let _ = path;
        false
    }
}

fn push_unique_candidate(out: &mut Vec<PathBuf>, seen: &mut HashSet<String>, path: PathBuf) {
    if !path.is_file() {
        return;
    }
    let key = normalize_path(&path).to_string_lossy().to_ascii_lowercase();
    if seen.insert(key) {
        out.push(path);
    }
}

fn python_has_core_deps(exe: &Path) -> bool {
    let mut cmd = Command::new(exe);
    cmd.arg("-X")
        .arg("utf8")
        .arg("-c")
        .arg("import pydantic, yaml")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    let Ok(mut child) = cmd.spawn() else {
        return false;
    };
    let deadline = Instant::now() + Duration::from_secs(3);
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return false;
                }
                thread::sleep(Duration::from_millis(20));
            }
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return false;
            }
        }
    }
}

fn python_cache() -> &'static Mutex<HashMap<String, String>> {
    static CACHE: OnceLock<Mutex<HashMap<String, String>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Parses Conda's `environments.txt` into candidate Python interpreter paths.
pub fn parse_conda_environments_txt(content: &str) -> Vec<PathBuf> {
    let mut out = Vec::new();
    for raw in content.trim_start_matches('\u{feff}').lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let dir = Path::new(line);
        let cand = if cfg!(windows) {
            dir.join("python.exe")
        } else {
            dir.join("bin").join("python")
        };
        out.push(cand);
    }
    out
}

fn collect_python_candidates(bases: &[&Path]) -> Vec<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    if let Ok(p) = env::var("QQBOT_PYTHON") {
        let trimmed = p.trim();
        if !trimmed.is_empty() {
            push_unique_candidate(&mut candidates, &mut seen, PathBuf::from(trimmed));
        }
    }
    let venv_rel = if cfg!(windows) {
        "Scripts\\python.exe"
    } else {
        "bin/python"
    };
    for base in bases {
        for name in [".venv", "venv"] {
            push_unique_candidate(&mut candidates, &mut seen, base.join(name).join(venv_rel));
        }
    }
    if let Ok(conda) = env::var("CONDA_PREFIX") {
        let c = Path::new(&conda);
        let cand = if cfg!(windows) {
            c.join("python.exe")
        } else {
            c.join("bin").join("python")
        };
        push_unique_candidate(&mut candidates, &mut seen, cand);
    }
    if let Some(path_os) = env::var_os("PATH") {
        let names: &[&str] = if cfg!(windows) {
            &["python.exe", "python3.exe"]
        } else {
            &["python3", "python"]
        };
        for dir in env::split_paths(&path_os) {
            if is_windows_apps_stub(&dir.join("python.exe")) {
                continue;
            }
            for name in names {
                push_unique_candidate(&mut candidates, &mut seen, dir.join(name));
            }
        }
    }
    #[cfg(windows)]
    {
        if let Ok(profile) = env::var("USERPROFILE") {
            let p = Path::new(&profile);
            for sub in ["anaconda3", "miniconda3", "Anaconda3", "Miniconda3"] {
                push_unique_candidate(&mut candidates, &mut seen, p.join(sub).join("python.exe"));
            }
            let envs_txt = p.join(".conda").join("environments.txt");
            if let Ok(content) = fs::read_to_string(envs_txt) {
                for cand in parse_conda_environments_txt(&content) {
                    push_unique_candidate(&mut candidates, &mut seen, cand);
                }
            }
        }
        for root in [
            r"C:\ProgramData\anaconda3\python.exe",
            r"C:\ProgramData\miniconda3\python.exe",
        ] {
            push_unique_candidate(&mut candidates, &mut seen, PathBuf::from(root));
        }
    }
    #[cfg(not(windows))]
    {
        if let Ok(home) = env::var("HOME") {
            let envs_txt = Path::new(&home).join(".conda").join("environments.txt");
            if let Ok(content) = fs::read_to_string(envs_txt) {
                for cand in parse_conda_environments_txt(&content) {
                    push_unique_candidate(&mut candidates, &mut seen, cand);
                }
            }
        }
    }
    candidates
}

fn python_cache_key(bases: &[&Path]) -> String {
    let mut parts: Vec<String> = bases
        .iter()
        .map(|b| normalize_path(b).to_string_lossy().to_ascii_lowercase())
        .collect();
    parts.push(env::var("QQBOT_PYTHON").unwrap_or_default());
    parts.push(env::var("CONDA_PREFIX").unwrap_or_default());
    parts.push(env::var("PATH").unwrap_or_default());
    parts.join("\0")
}

/// Discovers a Python interpreter that passes the core dependency probe (`pydantic` + `yaml`).
/// Returns `None` if no discovered candidate has the required dependencies.
pub fn find_working_python_executable_in_bases(bases: &[&Path]) -> Option<String> {
    let cache_key = format!("working\0{}", python_cache_key(bases));
    if let Some(hit) = python_cache()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(&cache_key)
        .cloned()
    {
        if !hit.is_empty() && Path::new(&hit).is_file() {
            return Some(hit);
        }
        if hit.is_empty() {
            return None;
        }
    }

    let candidates = collect_python_candidates(bases);
    let chosen = candidates
        .iter()
        .find(|cand| !is_windows_apps_stub(cand) && python_has_core_deps(cand))
        .map(|p| p.display().to_string());

    python_cache()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .insert(cache_key, chosen.clone().unwrap_or_default());
    chosen
}

/// Discovers a working Python interpreter (`pydantic` + `yaml`) for `home`.
pub fn find_working_python_executable(home: &Path) -> Option<String> {
    find_working_python_executable_in_bases(&[home])
}

/// Discovers the preferred working Python interpreter checking `QQBOT_PYTHON`, venvs under
/// `bases`, `CONDA_PREFIX`, every interpreter on `PATH`, common Conda locations, and
/// `~/.conda/environments.txt`. Candidates are probed for `pydantic` and `yaml` so
/// broken/unrelated Pythons (or the Microsoft Store stub) are skipped automatically.
pub fn find_python_executable_in_bases(bases: &[&Path]) -> String {
    if let Some(working) = find_working_python_executable_in_bases(bases) {
        return working;
    }
    let cache_key = python_cache_key(bases);
    if let Some(hit) = python_cache()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(&cache_key)
        .cloned()
    {
        if Path::new(&hit).is_file() || (!hit.contains('\\') && !hit.contains('/')) {
            return hit;
        }
    }

    let candidates = collect_python_candidates(bases);
    let chosen = candidates
        .iter()
        .find(|cand| !is_windows_apps_stub(cand))
        .map(|p| p.display().to_string())
        .unwrap_or_else(|| {
            if cfg!(windows) {
                "python".to_string()
            } else {
                "python3".to_string()
            }
        });

    python_cache()
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .insert(cache_key, chosen.clone());
    chosen
}

/// Discovers the preferred Python interpreter for `home`.
pub fn find_python_executable(home: &Path) -> String {
    find_python_executable_in_bases(&[home])
}

#[derive(Debug, Clone, Copy, Serialize)]
pub struct FallbackModel {
    pub id: &'static str,
    pub label: &'static str,
    pub group: &'static str,
}

/// Single-source-of-truth 23-model offline fallback catalog shared by Studio and MCP.
pub const FALLBACK_MODELS: &[FallbackModel; 23] = &[
    FallbackModel {
        id: "gemini-4-neon-high",
        label: "Gemini Neon (High)",
        group: "Gemini Neon",
    },
    FallbackModel {
        id: "gemini-4-neon-xhigh",
        label: "Gemini Neon (XHigh)",
        group: "Gemini Neon",
    },
    FallbackModel {
        id: "gemini-4-neon-medium",
        label: "Gemini Neon (Medium)",
        group: "Gemini Neon",
    },
    FallbackModel {
        id: "gemini-4-neon-low",
        label: "Gemini Neon (Low)",
        group: "Gemini Neon",
    },
    FallbackModel {
        id: "gemini-4-carbon-high",
        label: "Gemini Carbon (High)",
        group: "Gemini Carbon",
    },
    FallbackModel {
        id: "gemini-4-carbon-medium",
        label: "Gemini Carbon (Medium)",
        group: "Gemini Carbon",
    },
    FallbackModel {
        id: "gemini-4-carbon-low",
        label: "Gemini Carbon (Low)",
        group: "Gemini Carbon",
    },
    FallbackModel {
        id: "gemini-helium-high",
        label: "Gemini Helium (High)",
        group: "Gemini Helium",
    },
    FallbackModel {
        id: "gemini-helium-xhigh",
        label: "Gemini Helium (XHigh)",
        group: "Gemini Helium",
    },
    FallbackModel {
        id: "gemini-helium-medium",
        label: "Gemini Helium (Medium)",
        group: "Gemini Helium",
    },
    FallbackModel {
        id: "gemini-helium-low",
        label: "Gemini Helium (Low)",
        group: "Gemini Helium",
    },
    FallbackModel {
        id: "gemini-4-hydrogen-high",
        label: "Gemini Hydrogen (High)",
        group: "Gemini Hydrogen",
    },
    FallbackModel {
        id: "gemini-4-hydrogen-xhigh",
        label: "Gemini Hydrogen (XHigh)",
        group: "Gemini Hydrogen",
    },
    FallbackModel {
        id: "gemini-4-hydrogen-medium",
        label: "Gemini Hydrogen (Medium)",
        group: "Gemini Hydrogen",
    },
    FallbackModel {
        id: "gemini-4-hydrogen-low",
        label: "Gemini Hydrogen (Low)",
        group: "Gemini Hydrogen",
    },
    FallbackModel {
        id: "gemini-pro-orchestrator-neon",
        label: "Orchestrator (Neon)",
        group: "Orchestrator",
    },
    FallbackModel {
        id: "gemini-pro-orchestrator",
        label: "Orchestrator (Carbon)",
        group: "Orchestrator",
    },
    FallbackModel {
        id: "claude-opus-5-5-high",
        label: "Claude Opus 5.5 (High)",
        group: "Claude 5.5",
    },
    FallbackModel {
        id: "claude-opus-5-5-medium",
        label: "Claude Opus 5.5 (Medium)",
        group: "Claude 5.5",
    },
    FallbackModel {
        id: "claude-opus-5-5-low",
        label: "Claude Opus 5.5 (Low)",
        group: "Claude 5.5",
    },
    FallbackModel {
        id: "claude-sonnet-5-5-high",
        label: "Claude Sonnet 5.5 (High)",
        group: "Claude 5.5",
    },
    FallbackModel {
        id: "claude-sonnet-5-5-medium",
        label: "Claude Sonnet 5.5 (Medium)",
        group: "Claude 5.5",
    },
    FallbackModel {
        id: "claude-sonnet-5-5-low",
        label: "Claude Sonnet 5.5 (Low)",
        group: "Claude 5.5",
    },
];

/// Studio UI fallback model list (`{id, label, group, live}`).
pub fn fallback_models_studio_json() -> serde_json::Value {
    serde_json::Value::Array(
        FALLBACK_MODELS
            .iter()
            .map(|m| {
                serde_json::json!({
                    "id": m.id,
                    "label": m.label,
                    "group": m.group,
                    "live": false,
                })
            })
            .collect(),
    )
}

/// MCP `qqbot_models` offline fallback model list (`{id, label}`).
pub fn fallback_models_mcp_json() -> serde_json::Value {
    serde_json::Value::Array(
        FALLBACK_MODELS
            .iter()
            .map(|m| {
                serde_json::json!({
                    "id": m.id,
                    "label": m.label,
                })
            })
            .collect(),
    )
}

/// Unified application version sourced directly from the Cargo workspace.
pub const APP_VERSION: &str = env!("CARGO_PKG_VERSION");
/// Studio UI version string.
pub const STUDIO_VERSION: &str = "6.0";
/// Protocol version compatible with existing QQBot console/webchat sidecars.
pub const PROTOCOL_VERSION: &str = "v2.7";
/// Release series label.
pub const RELEASE_SERIES: &str = "v6";
/// Human-readable codename.
pub const CODENAME: &str = "qqbot-rs 6.0";
/// Console contract version.
pub const CONSOLE_VERSION: &str = "3.6.0";

/// Returns a unified JSON version descriptor shared across Core, CLI, and Studio.
pub fn version_info() -> serde_json::Value {
    serde_json::json!({
        "app_version": APP_VERSION,
        "version": APP_VERSION,
        "studio_version": STUDIO_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "release_series": RELEASE_SERIES,
        "codename": CODENAME,
        "console_version": CONSOLE_VERSION,
        "runtime": "rust",
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_conda_environments_txt_handles_bom_comments_and_blanks() {
        let sample = "\u{feff}# conda environments\r\n\r\n  D:\\conda\\base  \r\n# skip me\nD:\\conda\\base\\envs\\py312\n";
        let parsed = parse_conda_environments_txt(sample);
        if cfg!(windows) {
            assert_eq!(
                parsed,
                vec![
                    PathBuf::from(r"D:\conda\base\python.exe"),
                    PathBuf::from(r"D:\conda\base\envs\py312\python.exe"),
                ]
            );
        } else {
            assert_eq!(
                parsed,
                vec![
                    PathBuf::from(r"D:\conda\base").join("bin/python"),
                    PathBuf::from(r"D:\conda\base\envs\py312").join("bin/python"),
                ]
            );
        }
    }
}
