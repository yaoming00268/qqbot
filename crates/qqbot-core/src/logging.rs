//! Rotating crash-safe logger, panic hook, and fault/runtime log triage.

use chrono::Local;
use parking_lot::Mutex;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{BufWriter, Write};
use std::panic;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

const MAX_LOG_BYTES: u64 = 5 * 1024 * 1024;
const MAX_BACKUPS: usize = 3;
const FLUSH_THRESHOLD_BYTES: usize = 4096;

static LOGGER_STATE: OnceLock<Mutex<Option<RotatingLogger>>> = OnceLock::new();

struct RotatingLogger {
    path: PathBuf,
    crash_path: PathBuf,
    writer: Option<BufWriter<File>>,
    written_bytes: u64,
}

impl RotatingLogger {
    fn new(log_dir: &Path) -> std::io::Result<Self> {
        fs::create_dir_all(log_dir)?;
        let path = log_dir.join("core_runtime.log");
        let existing_len = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
        let file = OpenOptions::new().create(true).append(true).open(&path)?;
        Ok(Self {
            path,
            crash_path: log_dir.join("core_crash.log"),
            writer: Some(BufWriter::with_capacity(16 * 1024, file)),
            written_bytes: existing_len,
        })
    }

    fn rotate_if_needed(&mut self, max_bytes: u64, backups: usize) {
        if self.written_bytes < max_bytes {
            return;
        }
        if let Some(mut w) = self.writer.take() {
            let _ = w.flush();
        }
        for idx in (1..=backups).rev() {
            let src = if idx == 1 {
                self.path.clone()
            } else {
                self.path.with_extension(format!("log.{}", idx - 1))
            };
            let dst = self.path.with_extension(format!("log.{idx}"));
            if src.exists() {
                let _ = fs::rename(&src, &dst);
            }
        }
        if let Ok(file) = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)
        {
            self.written_bytes = 0;
            self.writer = Some(BufWriter::with_capacity(16 * 1024, file));
        }
    }

    fn ensure_writer(&mut self) -> Option<&mut BufWriter<File>> {
        if self.writer.is_none() {
            if let Ok(file) = OpenOptions::new()
                .create(true)
                .append(true)
                .open(&self.path)
            {
                self.written_bytes = fs::metadata(&self.path).map(|m| m.len()).unwrap_or(0);
                self.writer = Some(BufWriter::with_capacity(16 * 1024, file));
            }
        }
        self.writer.as_mut()
    }

    fn write_line(&mut self, level: &str, line: &str) {
        self.rotate_if_needed(MAX_LOG_BYTES, MAX_BACKUPS);
        let mut added = 0u64;
        if let Some(w) = self.ensure_writer() {
            if writeln!(w, "{line}").is_ok() {
                added = line.len() as u64 + 1;
            }
            if matches!(level, "ERROR" | "CRITICAL" | "FATAL" | "WARNING")
                || w.buffer().len() >= FLUSH_THRESHOLD_BYTES
            {
                let _ = w.flush();
            }
        }
        self.written_bytes = self.written_bytes.saturating_add(added);
    }

    fn flush(&mut self) {
        if let Some(w) = self.writer.as_mut() {
            let _ = w.flush();
        }
    }
}

/// Flushes any buffered runtime log entries to disk.
pub fn flush() {
    if let Some(slot) = LOGGER_STATE.get() {
        if let Some(logger) = slot.lock().as_mut() {
            logger.flush();
        }
    }
}

/// Initializes the global rotating file logger and installs a non-panicking crash hook.
pub fn init_diagnostics(log_dir: &Path) -> anyhow::Result<()> {
    let logger = RotatingLogger::new(log_dir)?;
    let crash_path = logger.crash_path.clone();
    let slot = LOGGER_STATE.get_or_init(|| Mutex::new(None));
    *slot.lock() = Some(logger);

    let prev = panic::take_hook();
    panic::set_hook(Box::new(move |info| {
        flush();
        let stamp = Local::now().format("%Y-%m-%d %H:%M:%S");
        let location = info
            .location()
            .map(|l| format!("{}:{}:{}", l.file(), l.line(), l.column()))
            .unwrap_or_else(|| "unknown".to_string());
        let entry = format!("\n[{stamp}] RUST_PANIC at {location}\n{info}\n");
        if let Ok(mut f) = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&crash_path)
        {
            let _ = f.write_all(entry.as_bytes());
        }
        prev(info);
    }));
    Ok(())
}

/// Writes a structured log line safely; broken stdout/stderr pipes are ignored.
pub fn log_line(level: &str, component: &str, message: &str) {
    let stamp = Local::now().format("%Y-%m-%d %H:%M:%S,%3f");
    let formatted = format!("{stamp} [{level}] ({component}) {message}");
    let _ = writeln!(std::io::stdout(), "{formatted}");
    if let Some(slot) = LOGGER_STATE.get() {
        if let Some(logger) = slot.lock().as_mut() {
            logger.write_line(level, &formatted);
        }
    }
}

pub fn info(component: &str, message: &str) {
    log_line("INFO", component, message);
}

pub fn warn(component: &str, message: &str) {
    log_line("WARNING", component, message);
}

pub fn error(component: &str, message: &str) {
    log_line("ERROR", component, message);
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct FaultReport {
    pub fault_log_exists: bool,
    pub fault_log_bytes: u64,
    pub access_violations: usize,
    pub fatal_headers: Vec<String>,
    pub top_threads_hint: String,
    pub runtime_log_exists: bool,
    pub runtime_log_bytes: u64,
    pub runtime_error_count: usize,
    pub runtime_warning_count: usize,
    pub crash_log_exists: bool,
    pub crash_log_bytes: u64,
    pub crash_entries: usize,
    pub top_signatures: Vec<LogSignature>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogSignature {
    pub count: usize,
    pub sample: String,
}

/// Analyzes `data/logs/core_fault.log` and `data/logs/core_runtime.log` without loading huge files unbounded.
pub fn analyze_logs(log_dir: &Path) -> FaultReport {
    let mut report = FaultReport::default();

    let fault_path = log_dir.join("core_fault.log");
    if let Ok(meta) = fs::metadata(&fault_path) {
        report.fault_log_exists = true;
        report.fault_log_bytes = meta.len();
        if let Ok(content) = read_tail_utf8(&fault_path, 256 * 1024) {
            let mut worker_threads = 0usize;
            for line in content.lines() {
                let lower = line.to_ascii_lowercase();
                if lower.contains("access violation") {
                    report.access_violations += 1;
                }
                if (lower.contains("fatal exception") || lower.contains("segmentation fault"))
                    && report.fatal_headers.len() < 10
                {
                    report.fatal_headers.push(line.trim().to_string());
                }
                if line.contains("concurrent\\futures\\thread.py") {
                    worker_threads += 1;
                }
            }
            if content.contains("yaml\\resolver.py") || content.contains("yaml/resolver.py") {
                report.top_threads_hint = format!(
                    "检测到 {worker_threads} 个 threadpool 帧及 yaml.safe_load 解析栈；常见于高频跨线程配置重载与 C 扩展共存。"
                );
            } else if worker_threads > 0 {
                report.top_threads_hint = format!("检测到 {worker_threads} 个 threadpool 帧。");
            }
        }
    }

    let runtime_path = log_dir.join("core_runtime.log");
    if let Ok(meta) = fs::metadata(&runtime_path) {
        report.runtime_log_exists = true;
        report.runtime_log_bytes = meta.len();
        if let Ok(content) = read_tail_utf8(&runtime_path, 512 * 1024) {
            let mut counts: BTreeMap<String, usize> = BTreeMap::new();
            for line in content.lines() {
                if line.contains("[ERROR]")
                    || line.contains("[CRITICAL]")
                    || line.contains("[FATAL]")
                {
                    report.runtime_error_count += 1;
                    let sig = normalize_log_line(line);
                    *counts.entry(sig).or_insert(0) += 1;
                } else if line.contains("[WARNING]") {
                    report.runtime_warning_count += 1;
                    let sig = normalize_log_line(line);
                    *counts.entry(sig).or_insert(0) += 1;
                } else if is_exception_line(line) {
                    report.runtime_error_count += 1;
                    let sig = normalize_log_line(line);
                    *counts.entry(sig).or_insert(0) += 1;
                }
            }
            let mut pairs: Vec<(String, usize)> = counts.into_iter().collect();
            pairs.sort_by_key(|a| std::cmp::Reverse(a.1));
            report.top_signatures = pairs
                .into_iter()
                .take(10)
                .map(|(sample, count)| LogSignature { count, sample })
                .collect();
        }
    }

    let crash_path = log_dir.join("core_crash.log");
    if let Ok(meta) = fs::metadata(&crash_path) {
        report.crash_log_exists = true;
        report.crash_log_bytes = meta.len();
        if let Ok(content) = read_tail_utf8(&crash_path, 256 * 1024) {
            report.crash_entries = content
                .lines()
                .filter(|l| l.contains("UNCAUGHT ") || l.contains("RUST_PANIC"))
                .count();
        }
    }

    report
}

fn is_exception_line(line: &str) -> bool {
    let trimmed = line.trim_start();
    [
        "RuntimeError:",
        "PermissionError:",
        "ValueError:",
        "TypeError:",
        "KeyError:",
        "OSError:",
        "MemoryError:",
    ]
    .iter()
    .any(|prefix| trimmed.starts_with(prefix))
}

/// Classifies a worker stdout/stderr line without mislabeling Python INFO logs on stderr.
pub fn classify_worker_log_level(line: &str, is_stderr: bool) -> &'static str {
    if line.contains("[CRITICAL]")
        || line.contains("[FATAL]")
        || line.contains("[ERROR]")
        || is_exception_line(line)
    {
        "ERROR"
    } else if line.contains("[WARNING]") {
        "WARNING"
    } else if line.contains("[INFO]") || line.contains("[DEBUG]") {
        "INFO"
    } else if is_stderr {
        "WARNING"
    } else {
        "INFO"
    }
}

/// Reads up to the last `max_bytes` from a file as lossy UTF-8.
pub fn read_tail_utf8(path: &Path, max_bytes: usize) -> std::io::Result<String> {
    use std::io::{Read, Seek, SeekFrom};
    let mut f = fs::File::open(path)?;
    let len = f.metadata()?.len();
    let start = len.saturating_sub(max_bytes as u64);
    f.seek(SeekFrom::Start(start))?;
    let mut buf = Vec::with_capacity((len - start) as usize);
    f.read_to_end(&mut buf)?;
    // Skip any split leading UTF-8 continuation bytes.
    let mut offset = 0;
    if start > 0 {
        while offset < buf.len() && (buf[offset] & 0b1100_0000) == 0b1000_0000 {
            offset += 1;
        }
    }
    Ok(String::from_utf8_lossy(&buf[offset..]).into_owned())
}

fn normalize_log_line(line: &str) -> String {
    let trimmed = line.trim();
    // Strip leading "YYYY-MM-DD HH:MM:SS[,mmm] " timestamp only when ASCII-valid and char-boundary safe.
    let bytes = trimmed.as_bytes();
    let rest = if bytes.len() >= 20
        && bytes[4] == b'-'
        && bytes[7] == b'-'
        && bytes[10] == b' '
        && bytes[13] == b':'
        && bytes[16] == b':'
        && bytes[..19]
            .iter()
            .enumerate()
            .all(|(i, b)| matches!(i, 4 | 7 | 10 | 13 | 16) || b.is_ascii_digit())
    {
        let mut idx = 19;
        if idx < bytes.len() && (bytes[idx] == b',' || bytes[idx] == b'.') {
            idx += 1;
            while idx < bytes.len() && bytes[idx].is_ascii_digit() {
                idx += 1;
            }
        }
        while idx < bytes.len() && bytes[idx].is_ascii_whitespace() {
            idx += 1;
        }
        if trimmed.is_char_boundary(idx) {
            trimmed[idx..].trim()
        } else {
            trimmed
        }
    } else {
        trimmed
    };
    let mut out = rest.to_string();
    if out.chars().count() > 140 {
        out = out.chars().take(140).collect::<String>() + "…";
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn analyze_logs_detects_access_violation_and_error_counts() {
        let dir = std::env::temp_dir().join(format!("qqbot_log_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        fs::write(
            dir.join("core_fault.log"),
            "Windows fatal exception: access violation\n  File \"yaml\\resolver.py\", line 152\n",
        )
        .unwrap();
        fs::write(
            dir.join("core_runtime.log"),
            "2026-12-21 20:57:36,259 [ERROR] (main_chat.py:1830) _watch: err\nRuntimeError: boom\n2026-12-21 20:57:37,000 [WARNING] (x.py:1) f: w\n",
        )
        .unwrap();
        let rep = analyze_logs(&dir);
        assert_eq!(rep.access_violations, 1);
        assert_eq!(rep.runtime_error_count, 2);
        assert_eq!(rep.runtime_warning_count, 1);
        assert!(rep.top_threads_hint.contains("yaml.safe_load"));
        // Regression test: multibyte UTF-8 straddling byte 24 must never panic.
        fs::write(
            dir.join("core_runtime.log"),
            "2026-12-21 12:34:56 aa中 [WARNING] unicode\n",
        )
        .unwrap();
        let rep2 = analyze_logs(&dir);
        assert_eq!(rep2.runtime_warning_count, 1);
        let _ = fs::remove_dir_all(&dir);
    }
}
