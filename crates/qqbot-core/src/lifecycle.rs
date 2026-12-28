//! Process lifecycle guards, stale lockfile diagnostics, and supervisor backoff.

use serde::{Deserialize, Serialize};
use std::fs::{self, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CorePidRecord {
    pub pid: u32,
    #[serde(default)]
    pub create_time: f64,
    #[serde(default)]
    pub home: String,
    #[serde(default)]
    pub started_at: f64,
    #[serde(default)]
    pub mode: String,
    #[serde(default)]
    pub runtime: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LockFileStatus {
    pub path: String,
    pub owner_pid: Option<u32>,
    pub namespace: Option<String>,
    pub owner_alive: bool,
    pub stale: bool,
    pub removed: bool,
}

/// Returns whether a process with `pid` currently appears alive.
#[cfg(windows)]
pub fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    use windows_sys::Win32::Foundation::{CloseHandle, STILL_ACTIVE};
    use windows_sys::Win32::System::Threading::{
        GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut exit_code: u32 = 0;
        let ok = GetExitCodeProcess(handle, &mut exit_code);
        CloseHandle(handle);
        ok != 0 && exit_code == STILL_ACTIVE as u32
    }
}

#[cfg(not(windows))]
pub fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    if Path::new("/proc").is_dir() {
        let proc_dir = PathBuf::from(format!("/proc/{pid}"));
        if !proc_dir.exists() {
            return false;
        }
        if let Ok(stat) = fs::read_to_string(proc_dir.join("stat")) {
            return parse_proc_stat_alive(&stat);
        }
        return true;
    }
    std::process::Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

/// Parses `/proc/<pid>/stat` and treats zombie (`Z`) and dead (`X`/`x`) entries as not alive.
pub fn parse_proc_stat_alive(stat: &str) -> bool {
    if let Some(rparen) = stat.rfind(')') {
        if let Some(state) = stat[rparen + 1..].trim_start().chars().next() {
            return !matches!(state, 'Z' | 'X' | 'x');
        }
    }
    true
}

/// Returns OS process creation time as Unix epoch seconds when available.
#[cfg(windows)]
pub fn process_create_time_unix(pid: u32) -> Option<f64> {
    if pid == 0 {
        return None;
    }
    use windows_sys::Win32::Foundation::{CloseHandle, FILETIME};
    use windows_sys::Win32::System::Threading::{
        GetProcessTimes, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    };
    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return None;
        }
        let mut creation = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let mut exit = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let mut kernel = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let mut user = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let ok = GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user);
        CloseHandle(handle);
        if ok == 0 {
            return None;
        }
        let ticks = ((creation.dwHighDateTime as u64) << 32) | (creation.dwLowDateTime as u64);
        let unix_secs = (ticks as f64) / 10_000_000.0 - 11_644_473_600.0;
        if unix_secs > 0.0 {
            Some(unix_secs)
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn process_create_time_unix(_pid: u32) -> Option<f64> {
    None
}

/// Checks whether `pid` is alive and matches `create_time` (when `> 0.0`) to guard against PID reuse.
pub fn is_pid_and_create_time_alive(pid: u32, create_time: f64) -> bool {
    if !is_pid_alive(pid) {
        return false;
    }
    if create_time > 0.0 {
        match process_create_time_unix(pid) {
            Some(actual_ct) => return (actual_ct - create_time).abs() <= 1.5,
            None => {
                if cfg!(windows) {
                    return false;
                }
            }
        }
    }
    true
}

/// Checks whether a `CorePidRecord` still belongs to the same live process (guards against PID reuse).
pub fn is_pid_record_alive(rec: &CorePidRecord) -> bool {
    is_pid_and_create_time_alive(rec.pid, rec.create_time)
}

/// RAII Windows Job Object configured with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`.
///
/// Ensures supervised workers and any grandchildren they spawn are terminated
/// together on forced timeout kill or supervisor crash.
#[cfg(windows)]
pub struct ProcessJob {
    handle: *mut std::ffi::c_void,
}

#[cfg(windows)]
unsafe impl Send for ProcessJob {}
#[cfg(windows)]
unsafe impl Sync for ProcessJob {}

#[cfg(windows)]
impl ProcessJob {
    pub fn new_kill_on_close() -> Option<Self> {
        use windows_sys::Win32::Foundation::CloseHandle;
        use windows_sys::Win32::System::JobObjects::{
            CreateJobObjectW, JobObjectExtendedLimitInformation, SetInformationJobObject,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
        };
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return None;
            }
            let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            let ok = SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &info as *const _ as *const std::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            );
            if ok == 0 {
                CloseHandle(handle);
                return None;
            }
            Some(Self { handle })
        }
    }

    /// Assigns an open process handle to this Job Object.
    ///
    /// # Safety
    /// `process_handle` must be a valid Windows process handle with quota/terminate access rights.
    pub unsafe fn assign_process_handle(&self, process_handle: *mut std::ffi::c_void) -> bool {
        if process_handle.is_null() {
            return false;
        }
        use windows_sys::Win32::System::JobObjects::AssignProcessToJobObject;
        unsafe { AssignProcessToJobObject(self.handle, process_handle) != 0 }
    }

    pub fn terminate(&self, exit_code: u32) -> bool {
        use windows_sys::Win32::System::JobObjects::TerminateJobObject;
        unsafe { TerminateJobObject(self.handle, exit_code) != 0 }
    }
}

#[cfg(windows)]
impl Drop for ProcessJob {
    fn drop(&mut self) {
        if !self.handle.is_null() {
            use windows_sys::Win32::Foundation::CloseHandle;
            unsafe {
                CloseHandle(self.handle);
            }
            self.handle = std::ptr::null_mut();
        }
    }
}

#[cfg(not(windows))]
pub struct ProcessJob;

#[cfg(not(windows))]
impl ProcessJob {
    pub fn new_kill_on_close() -> Option<Self> {
        None
    }

    /// # Safety
    /// Kept signature-identical with the Windows implementation.
    pub unsafe fn assign_process_handle(&self, _process_handle: *mut std::ffi::c_void) -> bool {
        false
    }

    pub fn terminate(&self, _exit_code: u32) -> bool {
        false
    }
}

/// Resumes all threads belonging to a process spawned with `CREATE_SUSPENDED`.
#[cfg(windows)]
pub fn resume_process_threads(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};

    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if snap == INVALID_HANDLE_VALUE || snap.is_null() {
            return false;
        }
        let mut entry: THREADENTRY32 = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
        let mut resumed_any = false;
        if Thread32First(snap, &mut entry) != 0 {
            loop {
                if entry.th32OwnerProcessID == pid {
                    let h_thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if !h_thread.is_null() {
                        if ResumeThread(h_thread) != u32::MAX {
                            resumed_any = true;
                        }
                        CloseHandle(h_thread);
                    }
                }
                if Thread32Next(snap, &mut entry) == 0 {
                    break;
                }
            }
        }
        CloseHandle(snap);
        resumed_any
    }
}

/// Sends a graceful termination signal to a child spawned in its own process group.
#[cfg(windows)]
pub fn send_graceful_stop_signal(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    use windows_sys::Win32::System::Console::{GenerateConsoleCtrlEvent, CTRL_BREAK_EVENT};
    unsafe { GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT, pid) != 0 }
}

#[cfg(not(windows))]
pub fn send_graceful_stop_signal(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    std::process::Command::new("kill")
        .args(["-TERM", &pid.to_string()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

/// Reads `data/core_runtime.json` if present.
pub fn read_core_pid(home: &Path) -> Option<CorePidRecord> {
    let p = home.join("data/core_runtime.json");
    let raw = fs::read_to_string(p).ok()?;
    serde_json::from_str::<CorePidRecord>(&raw).ok()
}

/// Atomically writes `data/core_runtime.json` using a temp file + rename.
pub fn write_core_pid(home: &Path, mode: &str, runtime: &str) -> anyhow::Result<PathBuf> {
    let dir = home.join("data");
    fs::create_dir_all(&dir)?;
    let target = dir.join("core_runtime.json");
    let tmp = dir.join(format!("core_runtime.{}.tmp", std::process::id()));
    let now = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0);
    let pid = std::process::id();
    let create_time = process_create_time_unix(pid).unwrap_or(now);
    let rec = CorePidRecord {
        pid,
        create_time,
        home: crate::canonicalize_clean(home).display().to_string(),
        started_at: now,
        mode: mode.to_string(),
        runtime: runtime.to_string(),
    };
    fs::write(&tmp, serde_json::to_string_pretty(&rec)?)?;
    fs::rename(&tmp, &target)?;
    Ok(target)
}

/// Removes `data/core_runtime.json` only if it still belongs to `expected_pid`.
pub fn remove_core_pid(home: &Path, expected_pid: u32) {
    let target = home.join("data/core_runtime.json");
    if let Some(rec) = read_core_pid(home) {
        if rec.pid == expected_pid {
            let _ = fs::remove_file(target);
        }
    }
}

/// Inspects `runtime.sqlite3.webchat-*.json.lock` files in `data_dir`.
///
/// Mirrors `src/web_gemini_agent/manual.py`, which stores JSON owner metadata
/// starting at byte 1 so Windows readers can inspect owner PID despite the
/// byte-0 sentinel range lock.
pub fn inspect_webchat_locks(data_dir: &Path, clean_stale: bool) -> Vec<LockFileStatus> {
    let mut results = Vec::new();
    let Ok(entries) = fs::read_dir(data_dir) else {
        return results;
    };
    for entry in entries.flatten() {
        let name = entry.file_name().to_string_lossy().to_string();
        if !(name.contains(".webchat-") && name.ends_with(".lock")) {
            continue;
        }
        let path = entry.path();
        let (owner_pid, namespace) = read_lock_owner_metadata(&path);
        let owner_alive = owner_pid.map(is_pid_alive).unwrap_or(false);
        let stale = owner_pid.is_some() && !owner_alive;
        let mut removed = false;
        if stale && clean_stale {
            removed = fs::remove_file(&path).is_ok();
        }
        results.push(LockFileStatus {
            path: path.display().to_string(),
            owner_pid,
            namespace,
            owner_alive,
            stale,
            removed,
        });
    }
    results
}

fn read_lock_owner_metadata(path: &Path) -> (Option<u32>, Option<String>) {
    let Ok(mut fh) = OpenOptions::new().read(true).open(path) else {
        return (None, None);
    };
    if fh.seek(SeekFrom::Start(1)).is_err() {
        return (None, None);
    }
    let mut buf = Vec::new();
    if fh.read_to_end(&mut buf).is_err() {
        return (None, None);
    }
    let text = String::from_utf8_lossy(&buf);
    let trimmed = text.trim();
    if let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) {
        let pid = val.get("pid").and_then(|v| v.as_u64()).map(|n| n as u32);
        let ns = val
            .get("namespace")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
        return (pid, ns);
    }
    (None, None)
}

/// Supervisor restart policy with exponential backoff and crash-loop circuit breaker.
#[derive(Debug, Clone)]
pub struct BackoffBreaker {
    base: Duration,
    max_delay: Duration,
    max_rapid_failures: u32,
    stable_reset_after: Duration,
    consecutive_failures: u32,
}

impl BackoffBreaker {
    pub fn new(base: Duration, max_delay: Duration, max_rapid_failures: u32) -> Self {
        Self {
            base,
            max_delay,
            max_rapid_failures,
            stable_reset_after: Duration::from_secs(120),
            consecutive_failures: 0,
        }
    }

    /// Records a worker run outcome and returns the next restart delay, or `None` if breaker tripped.
    pub fn on_exit(&mut self, uptime: Duration, exit_code: Option<i32>) -> Option<Duration> {
        if exit_code == Some(0) {
            self.consecutive_failures = 0;
            return None;
        }
        if uptime >= self.stable_reset_after {
            self.consecutive_failures = 1;
        } else {
            self.consecutive_failures = self.consecutive_failures.saturating_add(1);
        }
        if self.consecutive_failures > self.max_rapid_failures {
            return None;
        }
        let mult = 1u64
            .checked_shl(self.consecutive_failures.saturating_sub(1).min(10))
            .unwrap_or(u64::MAX);
        let delay = self.base.saturating_mul(mult.min(1024) as u32);
        Some(delay.min(self.max_delay))
    }

    pub fn consecutive_failures(&self) -> u32 {
        self.consecutive_failures
    }

    pub fn reset(&mut self) {
        self.consecutive_failures = 0;
    }
}

/// Formats a Windows or POSIX exit code with human-readable fault hints.
pub fn describe_exit_code(code: Option<i32>) -> String {
    match code {
        Some(0) => "正常退出 (0)".to_string(),
        Some(c) if c as u32 == 0xC000_0005 => "Windows Access Violation (0xC0000005)".to_string(),
        Some(c) if c as u32 == 0xC000_0409 => {
            "Windows Stack Buffer Overrun (0xC0000409)".to_string()
        }
        Some(c) if c as u32 == 0xC000_013A => "被 Ctrl+C / 控制台信号终止 (0xC000013A)".to_string(),
        Some(c) => format!("异常退出码 {c} (0x{:08X})", c as u32),
        None => "被外部信号终止".to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn backoff_breaker_escalates_resets_and_trips() {
        let mut b = BackoffBreaker::new(Duration::from_secs(2), Duration::from_secs(30), 3);
        assert_eq!(
            b.on_exit(Duration::from_secs(5), Some(1)),
            Some(Duration::from_secs(2))
        );
        assert_eq!(
            b.on_exit(Duration::from_secs(5), Some(1)),
            Some(Duration::from_secs(4))
        );
        assert_eq!(
            b.on_exit(Duration::from_secs(5), Some(1)),
            Some(Duration::from_secs(8))
        );
        // 4th rapid crash trips the breaker.
        assert_eq!(b.on_exit(Duration::from_secs(5), Some(1)), None);
        // Stable uptime resets to first retry step.
        assert_eq!(
            b.on_exit(Duration::from_secs(180), Some(1)),
            Some(Duration::from_secs(2))
        );
        // Clean exit stops restart loop.
        assert_eq!(b.on_exit(Duration::from_secs(5), Some(0)), None);
        assert_eq!(b.consecutive_failures(), 0);
        // Zero max_rapid_failures disables automatic restarts immediately.
        let mut no_retry = BackoffBreaker::new(Duration::from_secs(2), Duration::from_secs(30), 0);
        assert_eq!(no_retry.on_exit(Duration::from_secs(1), Some(42)), None);
        assert_eq!(no_retry.consecutive_failures(), 1);
    }

    #[test]
    fn webchat_lock_reader_identifies_stale_owner_and_cleans() {
        let dir = std::env::temp_dir().join(format!("qqbot_lock_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let lock = dir.join("runtime.sqlite3.webchat-dead.json.lock");
        // Byte 0 sentinel '\n', byte 1+ JSON metadata.
        fs::write(&lock, "\n{\"pid\":99999999,\"namespace\":\"onebot:dead\"}").unwrap();
        let before = inspect_webchat_locks(&dir, false);
        assert_eq!(before.len(), 1);
        assert!(before[0].stale);
        assert!(!before[0].removed);

        let after = inspect_webchat_locks(&dir, true);
        assert!(after[0].removed);
        assert!(!lock.exists());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn pid_guard_checks_owner_before_removal() {
        let dir = std::env::temp_dir().join(format!("qqbot_pid_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        write_core_pid(&dir, "onebot", "rust").unwrap();
        let rec = read_core_pid(&dir).unwrap();
        assert_eq!(rec.pid, std::process::id());
        assert!(is_pid_alive(rec.pid));
        assert!(is_pid_record_alive(&rec));
        assert!(!rec.home.starts_with(r"\\?\"));
        let mut wrong_ct = rec.clone();
        wrong_ct.create_time += 600.0;
        if process_create_time_unix(rec.pid).is_some() {
            assert!(!is_pid_record_alive(&wrong_ct));
        }
        remove_core_pid(&dir, rec.pid + 1);
        assert!(read_core_pid(&dir).is_some());
        remove_core_pid(&dir, rec.pid);
        assert!(read_core_pid(&dir).is_none());
        let _ = fs::remove_dir_all(&dir);
    }

    #[cfg(windows)]
    #[test]
    fn process_job_terminates_grandchild_on_terminate() {
        use std::os::windows::io::AsRawHandle;
        use std::process::Command;

        let dir = std::env::temp_dir().join(format!("qqbot_job_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let pid_file = dir.join("grandchild.pid");
        let job = ProcessJob::new_kill_on_close().expect("create job object");
        let py = format!(
            "import subprocess, sys, time; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); open(r'{}','w').write(str(p.pid)); time.sleep(60)",
            pid_file.display()
        );
        let mut child = Command::new("python")
            .args(["-c", &py])
            .spawn()
            .expect("spawn worker");
        assert!(unsafe { job.assign_process_handle(child.as_raw_handle()) });

        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        let mut grandchild_pid = 0u32;
        while std::time::Instant::now() < deadline {
            if let Ok(raw) = fs::read_to_string(&pid_file) {
                if let Ok(p) = raw.trim().parse::<u32>() {
                    grandchild_pid = p;
                    break;
                }
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(grandchild_pid > 0 && is_pid_alive(grandchild_pid));

        assert!(job.terminate(1));
        let _ = child.wait();
        let kill_deadline = std::time::Instant::now() + Duration::from_secs(3);
        while std::time::Instant::now() < kill_deadline && is_pid_alive(grandchild_pid) {
            std::thread::sleep(Duration::from_millis(50));
        }
        assert!(
            !is_pid_alive(grandchild_pid),
            "grandchild survived job termination"
        );
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn proc_stat_parser_rejects_zombie_and_dead_states() {
        assert!(!parse_proc_stat_alive("123 (python3) Z 1 123 123"));
        assert!(!parse_proc_stat_alive("123 (weird ) name) X 1 123"));
        assert!(parse_proc_stat_alive("123 (python3) S 1 123 123"));
    }

    #[cfg(windows)]
    #[test]
    fn suspended_spawn_assign_job_and_resume_works() {
        use std::os::windows::io::AsRawHandle;
        use std::os::windows::process::CommandExt;
        use std::process::Command;

        const CREATE_SUSPENDED: u32 = 0x0000_0004;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        let job = ProcessJob::new_kill_on_close().expect("create job object");
        let mut child = Command::new("python")
            .args(["-c", "import sys; sys.exit(0)"])
            .creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED)
            .spawn()
            .expect("spawn suspended");
        assert!(unsafe { job.assign_process_handle(child.as_raw_handle()) });
        assert!(resume_process_threads(child.id()));
        let status = child.wait().expect("wait child");
        assert_eq!(status.code(), Some(0));
    }
}
