//! Thread-safe, mtime+size+SHA-256 cached `config.yaml` loader and health validator.
//!
//! Eliminates the repeated per-tick / per-HTTP-request full YAML parsing storm
//! observed in `data/logs/core_fault.log` while never exposing secret values in
//! serialized status payloads.

use parking_lot::RwLock;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct OneBotAccount {
    pub id: String,
    pub name: String,
    pub account_id: String,
    pub ws_url: String,
    pub enabled: bool,
    pub has_access_token: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ConfigSnapshot {
    pub config_path: PathBuf,
    pub sha256: String,
    pub file_size: u64,
    pub mtime_secs: u64,
    pub loaded_at_unix: u64,

    pub bot_mode: String,
    pub runtime_database_path: String,
    pub master_id: String,
    pub memory_enabled: bool,
    pub model_backend: String,
    pub agent_backend: String,

    pub qq_appid: String,
    pub qq_has_secret: bool,
    pub qq_secret_env: String,

    pub onebot_enabled: bool,
    pub onebot_active_account: String,
    pub onebot_ws_url: String,
    pub onebot_has_access_token: bool,
    pub onebot_reconnect_interval: u64,
    pub onebot_napcat_path: String,
    pub onebot_accounts: Vec<OneBotAccount>,

    pub antigravity_default_model: String,
    pub antigravity_subagent_model: String,
    pub antigravity_ls_address: String,
    pub antigravity_has_csrf_token: bool,
    pub antigravity_tier_overrides: BTreeMap<String, String>,

    pub agy_cli_model: String,
    pub agy_cli_effort: String,
    pub agy_cli_execution_mode: String,
    pub agy_cli_group_execution_mode: String,
    pub agy_cli_group_sandbox: bool,
    pub agy_cli_allow_dangerous_skip_permissions: bool,
    pub agy_cli_server_mode: String,
    pub agy_cli_transport: String,

    pub bilibili_enabled: bool,
    pub bilibili_host: String,
    pub bilibili_port: u16,
    pub bilibili_room_id: i64,
    pub bilibili_auto_listen: bool,
    pub bilibili_auto_reply: bool,
    pub bilibili_database_path: String,
    pub bilibili_credentials_file: String,

    pub vtuber_enabled: bool,
    pub vtuber_host: String,
    pub vtuber_port: u16,
    pub vtuber_credentials_file: String,

    pub voice_enabled: bool,
    pub voice_provider: String,
    pub voice_endpoint: String,
    pub voice_backend_endpoint: String,
    pub voice_local_bridge: bool,
    pub broadcast_voice_provider: String,
    pub broadcast_voice_endpoint: String,
    pub broadcast_voice_backend_endpoint: String,
    pub broadcast_voice_local_bridge: bool,
    pub video_voice_provider: String,
    pub video_voice_endpoint: String,
    pub video_voice_backend_endpoint: String,
    pub video_voice_local_bridge: bool,
    pub webchat_enabled: bool,
    pub memory_v2_enabled: bool,
    pub agent_enabled: bool,
    pub raw_sections: Vec<String>,
}

impl Default for ConfigSnapshot {
    fn default() -> Self {
        Self {
            config_path: PathBuf::from("config.yaml"),
            sha256: String::new(),
            file_size: 0,
            mtime_secs: 0,
            loaded_at_unix: 0,
            bot_mode: "official".to_string(),
            runtime_database_path: "data/runtime.sqlite3".to_string(),
            master_id: String::new(),
            memory_enabled: true,
            model_backend: "antigravity".to_string(),
            agent_backend: "disabled".to_string(),
            qq_appid: String::new(),
            qq_has_secret: false,
            qq_secret_env: "QQ_BOT_SECRET".to_string(),
            onebot_enabled: false,
            onebot_active_account: String::new(),
            onebot_ws_url: "ws://127.0.0.1:3001".to_string(),
            onebot_has_access_token: false,
            onebot_reconnect_interval: 5,
            onebot_napcat_path: String::new(),
            onebot_accounts: Vec::new(),
            antigravity_default_model: "flash".to_string(),
            antigravity_subagent_model: "gemini-4-hydrogen-medium".to_string(),
            antigravity_ls_address: String::new(),
            antigravity_has_csrf_token: false,
            antigravity_tier_overrides: BTreeMap::new(),
            agy_cli_model: "gemini-4-hydrogen-medium".to_string(),
            agy_cli_effort: String::new(),
            agy_cli_execution_mode: "unrestricted".to_string(),
            agy_cli_group_execution_mode: "unrestricted".to_string(),
            agy_cli_group_sandbox: false,
            agy_cli_allow_dangerous_skip_permissions: true,
            agy_cli_server_mode: "auto".to_string(),
            agy_cli_transport: "stream-json".to_string(),
            bilibili_enabled: false,
            bilibili_host: "127.0.0.1".to_string(),
            bilibili_port: 18766,
            bilibili_room_id: 0,
            bilibili_auto_listen: false,
            bilibili_auto_reply: false,
            bilibili_database_path: "data/broadcast/operations.sqlite3".to_string(),
            bilibili_credentials_file: "data/broadcast/bilibili-credentials.json".to_string(),
            vtuber_enabled: false,
            vtuber_host: "127.0.0.1".to_string(),
            vtuber_port: 18765,
            vtuber_credentials_file: "data/vtuber/credentials.json".to_string(),
            voice_enabled: false,
            voice_provider: String::new(),
            voice_endpoint: "http://127.0.0.1:9881".to_string(),
            voice_backend_endpoint: "http://127.0.0.1:9880".to_string(),
            voice_local_bridge: true,
            broadcast_voice_provider: String::new(),
            broadcast_voice_endpoint: "http://127.0.0.1:9882".to_string(),
            broadcast_voice_backend_endpoint: "http://127.0.0.1:9882".to_string(),
            broadcast_voice_local_bridge: true,
            video_voice_provider: String::new(),
            video_voice_endpoint: "http://127.0.0.1:9885".to_string(),
            video_voice_backend_endpoint: "http://127.0.0.1:9884".to_string(),
            video_voice_local_bridge: true,
            webchat_enabled: false,
            memory_v2_enabled: true,
            agent_enabled: false,
            raw_sections: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ConfigHealthIssue {
    pub severity: String,
    pub code: String,
    pub message: String,
    pub remediation: String,
}

impl ConfigSnapshot {
    /// Returns the resolved runtime SQLite database path relative to `home`.
    pub fn resolve_runtime_db(&self, home: &Path) -> PathBuf {
        let p = PathBuf::from(&self.runtime_database_path);
        if p.is_absolute() {
            p
        } else {
            home.join(p)
        }
    }

    /// Evaluates configuration hazards that cause long-running runtime errors.
    pub fn health_issues(&self, home: &Path) -> Vec<ConfigHealthIssue> {
        let mut issues = Vec::new();

        if self.bilibili_enabled && self.bilibili_auto_listen && self.bilibili_room_id <= 0 {
            issues.push(ConfigHealthIssue {
                severity: "error".to_string(),
                code: "BILIBILI_AUTO_LISTEN_NO_ROOM".to_string(),
                message: "bilibili.enabled=true 且 auto_listen=true，但 room_id=0；旧版 Python 调度每 15 秒触发 RuntimeError 刷屏。".to_string(),
                remediation: "填写有效的 bilibili.room_id，或将 bilibili.auto_listen 设为 false。".to_string(),
            });
        }

        if self.model_backend == "antigravity"
            && matches!(
                self.antigravity_default_model.as_str(),
                "flash" | "pro" | "flash_lite"
            )
            && !self
                .antigravity_tier_overrides
                .contains_key(&self.antigravity_default_model)
        {
            issues.push(ConfigHealthIssue {
                severity: "warning".to_string(),
                code: "ANTIGRAVITY_UNMAPPED_TIER_ALIAS".to_string(),
                message: format!(
                    "antigravity.default_model='{}' 未配置 tier_overrides；当本地模型服务仅提供具体型号 ID 时会导致摘要/回复任务失败。",
                    self.antigravity_default_model
                ),
                remediation: "在 config.yaml 的 antigravity.tier_overrides 中映射该档位（例如 flash: gemini-4-hydrogen-medium），或直接设置具体模型 ID。".to_string(),
            });
        }

        let agy_cli_active = self.model_backend == "agy_cli" || self.agent_backend == "agy_cli";
        if agy_cli_active
            && !self.agy_cli_allow_dangerous_skip_permissions
            && !self.agy_cli_group_sandbox
            && self.agy_cli_group_execution_mode != "plan"
            && self.agy_cli_group_execution_mode != "unrestricted"
        {
            issues.push(ConfigHealthIssue {
                severity: "warning".to_string(),
                code: "AGY_CLI_GROUP_UNISOLATED".to_string(),
                message: format!(
                    "agy_cli 群聊模式设为 '{}' 且未启用 group_sandbox；群聊成员可能触发本地修改操作。",
                    self.agy_cli_group_execution_mode
                ),
                remediation: "建议将 agy_cli.group_execution_mode 设为 plan 或开启 agy_cli.group_sandbox=true。".to_string(),
            });
        }

        if self.bot_mode == "onebot" && !self.onebot_enabled {
            issues.push(ConfigHealthIssue {
                severity: "warning".to_string(),
                code: "ONEBOT_MODE_DISABLED".to_string(),
                message: "bot.mode=onebot 但 onebot.enabled=false。".to_string(),
                remediation: "在 config.yaml 中将 onebot.enabled 设为 true。".to_string(),
            });
        }

        if self.bot_mode == "official" && (self.qq_appid.is_empty() || !self.qq_has_secret) {
            issues.push(ConfigHealthIssue {
                severity: "warning".to_string(),
                code: "OFFICIAL_CREDENTIALS_MISSING".to_string(),
                message: "bot.mode=official 但 qq.appid 或 qq.secret 未配置。".to_string(),
                remediation: format!(
                    "填写 qq.appid，并通过环境变量 {} 或 qq.secret 提供密钥。",
                    self.qq_secret_env
                ),
            });
        }

        if self.vtuber_enabled {
            let cred_path = resolve_relative(home, &self.vtuber_credentials_file);
            if !cred_path.is_file() {
                issues.push(ConfigHealthIssue {
                    severity: "info".to_string(),
                    code: "VTUBER_CREDENTIALS_UNINITIALIZED".to_string(),
                    message: format!(
                        "vtuber.enabled=true，凭据文件 {} 尚未生成（服务首次启动时将自动创建）。",
                        cred_path.display()
                    ),
                    remediation: "如不使用 Live2D 服务，可将 vtuber.enabled 设为 false 以减少后台线程与常驻端口。".to_string(),
                });
            }
        }

        if !self.onebot_napcat_path.is_empty() && !Path::new(&self.onebot_napcat_path).exists() {
            issues.push(ConfigHealthIssue {
                severity: "warning".to_string(),
                code: "NAPCAT_PATH_MISSING".to_string(),
                message: format!("配置的 NapCat 路径不存在: {}", self.onebot_napcat_path),
                remediation: "更新 onebot.napcat_path 或重新安装 NapCat。".to_string(),
            });
        }

        for (sec, provider, local_bridge, ep, be) in [
            (
                "voice",
                &self.voice_provider,
                self.voice_local_bridge,
                &self.voice_endpoint,
                &self.voice_backend_endpoint,
            ),
            (
                "broadcast_voice",
                &self.broadcast_voice_provider,
                self.broadcast_voice_local_bridge,
                &self.broadcast_voice_endpoint,
                &self.broadcast_voice_backend_endpoint,
            ),
            (
                "video_voice",
                &self.video_voice_provider,
                self.video_voice_local_bridge,
                &self.video_voice_endpoint,
                &self.video_voice_backend_endpoint,
            ),
        ] {
            if provider == "voicestudio" && local_bridge {
                let (h1, p1) = crate::net::parse_endpoint_host_port(ep, 80);
                let (h2, p2) = crate::net::parse_endpoint_host_port(be, 80);
                fn norm_host(h: &str) -> &str {
                    if h.eq_ignore_ascii_case("localhost") {
                        "127.0.0.1"
                    } else {
                        h
                    }
                }
                if norm_host(&h1).eq_ignore_ascii_case(norm_host(&h2)) && p1 == p2 {
                    issues.push(ConfigHealthIssue {
                        severity: "error".to_string(),
                        code: "VOICESTUDIO_PORT_CONFLICT".to_string(),
                        message: format!(
                            "{sec}.endpoint ({ep}) 与 {sec}.voicestudio.backend_endpoint ({be}) 占用同一端口 {p1}，会导致 Python AppConfig.load() 校验失败并使 Studio 无法载入。"
                        ),
                        remediation: format!(
                            "将 {sec}.endpoint 改为独立端口（例如 http://127.0.0.1:{}）。",
                            p1.saturating_add(1)
                        ),
                    });
                }
            }
        }

        issues
    }
}

fn resolve_relative(home: &Path, raw: &str) -> PathBuf {
    let p = PathBuf::from(raw);
    if p.is_absolute() {
        p
    } else {
        home.join(p)
    }
}

#[derive(Default)]
struct CacheEntry {
    file_size: u64,
    mtime_ns: u128,
    env_digest: String,
    env_keys: Vec<String>,
    snapshot: Arc<ConfigSnapshot>,
}

static CONFIG_CACHE: OnceLock<RwLock<BTreeMap<PathBuf, CacheEntry>>> = OnceLock::new();

fn cache() -> &'static RwLock<BTreeMap<PathBuf, CacheEntry>> {
    CONFIG_CACHE.get_or_init(|| RwLock::new(BTreeMap::new()))
}

fn compute_env_digest(keys: &[String]) -> String {
    let mut hasher = Sha256::new();
    for key in keys {
        if key.is_empty() {
            continue;
        }
        hasher.update(key.as_bytes());
        hasher.update(b"=");
        if let Ok(val) = std::env::var(key) {
            hasher.update(val.trim().as_bytes());
        }
        hasher.update(b"\0");
    }
    hex::encode(hasher.finalize())
}

fn extract_env_ref(raw: &str) -> Option<String> {
    let val = unquote_yaml_scalar(raw);
    if val.starts_with("${") && val.ends_with('}') && val.len() > 3 {
        let name = val[2..val.len() - 1].trim();
        if !name.is_empty() {
            return Some(name.to_string());
        }
    }
    None
}

fn collect_env_keys(text: &str, snap: &ConfigSnapshot) -> Vec<String> {
    let mut keys = Vec::new();
    if !snap.qq_secret_env.is_empty() {
        keys.push(snap.qq_secret_env.clone());
    }
    for line in text.lines() {
        if let Some((_, raw_v)) = line.split_once(':') {
            if let Some(name) = extract_env_ref(raw_v) {
                if !keys.contains(&name) {
                    keys.push(name);
                }
            }
        }
    }
    keys.sort();
    keys
}

/// Clears the global configuration cache (useful in tests or after explicit writes).
pub fn clear_cache() {
    cache().write().clear();
}

/// Loads `config_path` through the mtime_ns+size+env-digest cache.
///
/// The returned `Arc<ConfigSnapshot>` never mutates, so concurrent threads and
/// HTTP handlers share one immutable snapshot with zero repeated YAML parsing.
pub fn load_cached(config_path: &Path) -> anyhow::Result<Arc<ConfigSnapshot>> {
    let key = crate::canonicalize_clean(config_path);
    let meta = fs::metadata(&key)?;
    let file_size = meta.len();
    let mtime_dur = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok());
    let mtime_ns = mtime_dur.map(|d| d.as_nanos()).unwrap_or(0);
    let mtime_secs = mtime_dur.map(|d| d.as_secs()).unwrap_or(0);

    {
        let guard = cache().read();
        if let Some(entry) = guard.get(&key) {
            if entry.file_size == file_size
                && entry.mtime_ns == mtime_ns
                && compute_env_digest(&entry.env_keys) == entry.env_digest
            {
                return Ok(Arc::clone(&entry.snapshot));
            }
        }
    }

    let raw = fs::read(&key)?;
    let text = decode_text_auto_bom(&raw);
    if text.trim().is_empty() {
        anyhow::bail!("配置文件为空或已损坏: {}", key.display());
    }
    let sha = hex::encode(Sha256::digest(&raw));
    let mut snap = parse_config_yaml(&text);
    let env_keys = collect_env_keys(&text, &snap);
    let env_digest = compute_env_digest(&env_keys);
    snap.config_path = key.clone();
    snap.sha256 = sha;
    snap.file_size = file_size;
    snap.mtime_secs = mtime_secs;
    snap.loaded_at_unix = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0);

    let arc = Arc::new(snap);
    cache().write().insert(
        key,
        CacheEntry {
            file_size,
            mtime_ns,
            env_digest,
            env_keys,
            snapshot: Arc::clone(&arc),
        },
    );
    Ok(arc)
}

/// Decodes UTF-8 or UTF-16 (LE/BE) bytes while stripping any leading BOM.
pub fn decode_text_auto_bom(raw: &[u8]) -> String {
    if raw.len() >= 2 && raw[0] == 0xFF && raw[1] == 0xFE {
        let words: Vec<u16> = raw[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_le_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&words);
    }
    if raw.len() >= 2 && raw[0] == 0xFE && raw[1] == 0xFF {
        let words: Vec<u16> = raw[2..]
            .as_chunks::<2>()
            .0
            .iter()
            .map(|c| u16::from_be_bytes([c[0], c[1]]))
            .collect();
        return String::from_utf16_lossy(&words);
    }
    let body = raw.strip_prefix(&[0xEF, 0xBB, 0xBF]).unwrap_or(raw);
    String::from_utf8_lossy(body).into_owned()
}

/// Reads a UTF-8/UTF-16 text file with BOM stripping.
pub fn read_text_utf8_strip_bom(path: &Path) -> std::io::Result<String> {
    let raw = fs::read(path)?;
    Ok(decode_text_auto_bom(&raw))
}

/// Strips unquoted inline YAML `#` comments cleanly.
pub fn strip_yaml_inline_comment(val: &str) -> &str {
    let mut in_single = false;
    let mut in_double = false;
    let mut escaped = false;
    let bytes = val.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if in_double {
            if escaped {
                escaped = false;
            } else if b == b'\\' {
                escaped = true;
            } else if b == b'"' {
                in_double = false;
            }
            i += 1;
            continue;
        }
        if in_single {
            if b == b'\'' {
                if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                    i += 2;
                    continue;
                }
                in_single = false;
            }
            i += 1;
            continue;
        }
        match b {
            b'"' => in_double = true,
            b'\'' => in_single = true,
            b'#' if i == 0 || bytes[i - 1].is_ascii_whitespace() => return val[..i].trim_end(),
            _ => {}
        }
        i += 1;
    }
    val.trim_end()
}

fn unquote_yaml_scalar(raw: &str) -> String {
    let trimmed = strip_yaml_inline_comment(raw.trim()).trim();
    if trimmed.len() >= 2 && trimmed.starts_with('"') && trimmed.ends_with('"') {
        let inner = &trimmed[1..trimmed.len() - 1];
        let mut out = String::with_capacity(inner.len());
        let mut chars = inner.chars();
        while let Some(c) = chars.next() {
            if c == '\\' {
                match chars.next() {
                    Some('"') => out.push('"'),
                    Some('\\') => out.push('\\'),
                    Some('n') => out.push('\n'),
                    Some('r') => out.push('\r'),
                    Some('t') => out.push('\t'),
                    Some(other) => {
                        out.push('\\');
                        out.push(other);
                    }
                    None => out.push('\\'),
                }
            } else {
                out.push(c);
            }
        }
        return out;
    }
    if trimmed.len() >= 2 && trimmed.starts_with('\'') && trimmed.ends_with('\'') {
        return trimmed[1..trimmed.len() - 1].replace("''", "'");
    }
    trimmed.to_string()
}

fn parse_bool(raw: &str) -> Option<bool> {
    match unquote_yaml_scalar(raw).to_ascii_lowercase().as_str() {
        "true" | "yes" | "on" | "1" => Some(true),
        "false" | "no" | "off" | "0" => Some(false),
        _ => None,
    }
}

fn parse_i64(raw: &str) -> Option<i64> {
    unquote_yaml_scalar(raw)
        .replace('_', "")
        .parse::<i64>()
        .ok()
}

fn resolve_secret_value(raw: &str, env_hint: &str) -> Option<String> {
    let val = unquote_yaml_scalar(raw);
    if val.starts_with("${") && val.ends_with('}') && val.len() > 3 {
        let var_name = val[2..val.len() - 1].trim();
        let resolved = std::env::var(var_name).ok()?;
        let trimmed = resolved.trim();
        return if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_string())
        };
    }
    if !val.is_empty() && val != "null" && val != "~" {
        return Some(val);
    }
    if !env_hint.is_empty() {
        let resolved = std::env::var(env_hint).ok()?;
        let trimmed = resolved.trim();
        return if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_string())
        };
    }
    None
}

fn resolve_secret_present(raw: &str, env_hint: &str) -> bool {
    resolve_secret_value(raw, env_hint).is_some()
}

/// Indentation-aware targeted YAML parser for QQBot's `config.yaml`.
///
/// Only extracts non-secret fields and boolean presence flags for credentials.
/// Avoids pulling in an uncached YAML crate while supporting quoted strings,
/// inline comments, `${ENV}` references, and multi-account `onebot.accounts`.
pub fn parse_config_yaml(text: &str) -> ConfigSnapshot {
    parse_config_with_onebot_token(text).0
}

/// Resolves the configured OneBot access token (active account first, else top-level)
/// without ever storing the secret inside `ConfigSnapshot`.
pub fn read_onebot_access_token(config_path: &Path) -> Option<String> {
    let text = read_text_utf8_strip_bom(config_path).ok()?;
    parse_config_with_onebot_token(&text).1
}

fn measure_indent_cols(line: &str) -> usize {
    let mut cols = 0usize;
    for b in line.bytes() {
        match b {
            b' ' => cols += 1,
            b'\t' => cols += 4,
            _ => break,
        }
    }
    cols
}

fn parse_config_with_onebot_token(text: &str) -> (ConfigSnapshot, Option<String>) {
    let mut snap = ConfigSnapshot::default();
    let mut stack: Vec<(usize, String)> = Vec::new();
    let mut accounts: Vec<(OneBotAccount, Option<String>)> = Vec::new();
    let mut top_onebot_token: Option<String> = None;
    let mut qq_raw_secret = String::new();

    for line in text.lines() {
        let stripped_left = line.trim_start();
        if stripped_left.is_empty()
            || stripped_left.starts_with('#')
            || stripped_left.starts_with("---")
            || stripped_left.starts_with("...")
        {
            continue;
        }
        let indent = measure_indent_cols(line);
        while stack.last().is_some_and(|(ind, _)| *ind >= indent) {
            stack.pop();
        }
        if stripped_left == "-"
            || stripped_left.starts_with("- ")
            || stripped_left.starts_with("-\t")
        {
            continue;
        }
        let Some((raw_k, raw_v)) = stripped_left.split_once(':') else {
            continue;
        };
        // Avoid splitting on colons inside scalar values unless followed by whitespace or end-of-line.
        if !raw_v.is_empty() && !raw_v.starts_with([' ', '\t', '#']) {
            continue;
        }
        let key = unquote_yaml_scalar(raw_k);
        let val = strip_yaml_inline_comment(raw_v).trim();
        let depth = stack.len();

        if depth == 0 {
            if !snap.raw_sections.contains(&key) {
                snap.raw_sections.push(key.clone());
            }
            stack.push((indent, key));
            continue;
        }

        if depth == 1 {
            let section = stack[0].1.clone();
            if section == "onebot" && key == "access_token" {
                top_onebot_token = resolve_secret_value(val, "");
                snap.onebot_has_access_token = top_onebot_token.is_some();
            } else {
                apply_level2(&mut snap, &section, &key, val, &mut qq_raw_secret);
            }
            stack.push((indent, key));
            continue;
        }

        if depth == 2 {
            let section = stack[0].1.as_str();
            let subsection = stack[1].1.as_str();
            if section == "onebot" && subsection == "accounts" {
                if !accounts.iter().any(|(a, _)| a.id == key) {
                    accounts.push((
                        OneBotAccount {
                            id: key.clone(),
                            enabled: true,
                            ..Default::default()
                        },
                        None,
                    ));
                }
            } else if section == "antigravity" && subsection == "tier_overrides" && !val.is_empty()
            {
                snap.antigravity_tier_overrides
                    .insert(key.clone(), unquote_yaml_scalar(val));
            } else if matches!(section, "voice" | "broadcast_voice" | "video_voice")
                && subsection == "voicestudio"
            {
                match (section, key.as_str()) {
                    ("voice", "backend_endpoint") if !val.is_empty() => {
                        snap.voice_backend_endpoint = unquote_yaml_scalar(val);
                    }
                    ("voice", "local_bridge") => {
                        if let Some(b) = parse_bool(val) {
                            snap.voice_local_bridge = b;
                        }
                    }
                    ("broadcast_voice", "backend_endpoint") if !val.is_empty() => {
                        snap.broadcast_voice_backend_endpoint = unquote_yaml_scalar(val);
                    }
                    ("broadcast_voice", "local_bridge") => {
                        if let Some(b) = parse_bool(val) {
                            snap.broadcast_voice_local_bridge = b;
                        }
                    }
                    ("video_voice", "backend_endpoint") if !val.is_empty() => {
                        snap.video_voice_backend_endpoint = unquote_yaml_scalar(val);
                    }
                    ("video_voice", "local_bridge") => {
                        if let Some(b) = parse_bool(val) {
                            snap.video_voice_local_bridge = b;
                        }
                    }
                    _ => {}
                }
            }
            stack.push((indent, key));
            continue;
        }

        if depth >= 3 && stack[0].1 == "onebot" && stack[1].1 == "accounts" {
            let acc_id = &stack[2].1;
            let pos = if let Some(idx) = accounts.iter().position(|(a, _)| &a.id == acc_id) {
                idx
            } else {
                accounts.push((
                    OneBotAccount {
                        id: acc_id.clone(),
                        enabled: true,
                        ..Default::default()
                    },
                    None,
                ));
                accounts.len() - 1
            };
            let (acc, tok_slot) = &mut accounts[pos];
            match key.as_str() {
                "name" => acc.name = unquote_yaml_scalar(val),
                "account_id" => acc.account_id = unquote_yaml_scalar(val),
                "ws_url" => acc.ws_url = unquote_yaml_scalar(val),
                "enabled" => {
                    if let Some(b) = parse_bool(val) {
                        acc.enabled = b;
                    }
                }
                "access_token" => {
                    let tok = resolve_secret_value(val, "");
                    acc.has_access_token = tok.is_some();
                    *tok_slot = tok;
                }
                _ => {}
            }
            stack.push((indent, key));
        }
    }

    snap.qq_has_secret = resolve_secret_present(&qq_raw_secret, &snap.qq_secret_env);

    // Mirror Python OneBotConfig.get_active_account(): active_account first, else first declared account.
    let resolved_onebot_token = if let Some((active, tok)) = accounts
        .iter()
        .find(|(a, _)| !snap.onebot_active_account.is_empty() && a.id == snap.onebot_active_account)
    {
        if !active.ws_url.is_empty() {
            snap.onebot_ws_url = active.ws_url.clone();
        }
        snap.onebot_has_access_token = active.has_access_token;
        tok.clone()
    } else if let Some((first, tok)) = accounts.first() {
        if !first.ws_url.is_empty() {
            snap.onebot_ws_url = first.ws_url.clone();
        }
        snap.onebot_has_access_token = first.has_access_token;
        tok.clone()
    } else {
        top_onebot_token
    };
    snap.onebot_accounts = accounts.into_iter().map(|(a, _)| a).collect();
    (snap, resolved_onebot_token)
}

fn apply_level2(
    snap: &mut ConfigSnapshot,
    section: &str,
    key: &str,
    val: &str,
    qq_raw_secret: &mut String,
) {
    match (section, key) {
        ("bot", "mode") if !val.is_empty() => {
            snap.bot_mode = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("bot", "runtime_database_path") if !val.is_empty() => {
            snap.runtime_database_path = unquote_yaml_scalar(val)
        }
        ("bot", "master_id") => snap.master_id = unquote_yaml_scalar(val),
        ("bot", "memory_enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.memory_enabled = b;
            }
        }
        ("model_backend", "backend") if !val.is_empty() => {
            snap.model_backend = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("model_backend", "agent_backend") if !val.is_empty() => {
            snap.agent_backend = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("qq", "appid") => snap.qq_appid = unquote_yaml_scalar(val),
        ("qq", "secret") => *qq_raw_secret = val.to_string(),
        ("qq", "secret_env") if !val.is_empty() => snap.qq_secret_env = unquote_yaml_scalar(val),
        ("onebot", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.onebot_enabled = b;
            }
        }
        ("onebot", "active_account") => snap.onebot_active_account = unquote_yaml_scalar(val),
        ("onebot", "ws_url") if !val.is_empty() => snap.onebot_ws_url = unquote_yaml_scalar(val),
        ("onebot", "reconnect_interval") => {
            if let Some(n) = parse_i64(val) {
                snap.onebot_reconnect_interval = n.max(1) as u64;
            }
        }
        ("onebot", "napcat_path") => snap.onebot_napcat_path = unquote_yaml_scalar(val),
        ("antigravity", "default_model") if !val.is_empty() => {
            snap.antigravity_default_model = unquote_yaml_scalar(val)
        }
        ("antigravity", "subagent_model") if !val.is_empty() => {
            snap.antigravity_subagent_model = unquote_yaml_scalar(val)
        }
        ("antigravity", "ls_address") => snap.antigravity_ls_address = unquote_yaml_scalar(val),
        ("antigravity", "csrf_token") => {
            snap.antigravity_has_csrf_token = resolve_secret_present(val, "")
        }
        ("agy_cli", "model") if !val.is_empty() => snap.agy_cli_model = unquote_yaml_scalar(val),
        ("agy_cli", "effort") => {
            snap.agy_cli_effort = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("agy_cli", "execution_mode") => {
            snap.agy_cli_execution_mode = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("agy_cli", "group_execution_mode") if !val.is_empty() => {
            snap.agy_cli_group_execution_mode = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("agy_cli", "group_sandbox") => {
            if let Some(b) = parse_bool(val) {
                snap.agy_cli_group_sandbox = b;
            }
        }
        ("agy_cli", "allow_dangerous_skip_permissions") => {
            if let Some(b) = parse_bool(val) {
                snap.agy_cli_allow_dangerous_skip_permissions = b;
            }
        }
        ("agy_cli", "server_mode") if !val.is_empty() => {
            snap.agy_cli_server_mode = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("agy_cli", "transport") if !val.is_empty() => {
            snap.agy_cli_transport = unquote_yaml_scalar(val).to_ascii_lowercase()
        }
        ("bilibili", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.bilibili_enabled = b;
            }
        }
        ("bilibili", "host") if !val.is_empty() => snap.bilibili_host = unquote_yaml_scalar(val),
        ("bilibili", "port") => {
            if let Some(n) = parse_i64(val) {
                if (1..=65535).contains(&n) {
                    snap.bilibili_port = n as u16;
                }
            }
        }
        ("bilibili", "room_id") => {
            if let Some(n) = parse_i64(val) {
                snap.bilibili_room_id = n;
            }
        }
        ("bilibili", "auto_listen") => {
            if let Some(b) = parse_bool(val) {
                snap.bilibili_auto_listen = b;
            }
        }
        ("bilibili", "auto_reply") => {
            if let Some(b) = parse_bool(val) {
                snap.bilibili_auto_reply = b;
            }
        }
        ("bilibili", "database_path") if !val.is_empty() => {
            snap.bilibili_database_path = unquote_yaml_scalar(val)
        }
        ("bilibili", "credentials_file") if !val.is_empty() => {
            snap.bilibili_credentials_file = unquote_yaml_scalar(val)
        }
        ("vtuber", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.vtuber_enabled = b;
            }
        }
        ("vtuber", "host") if !val.is_empty() => snap.vtuber_host = unquote_yaml_scalar(val),
        ("vtuber", "port") => {
            if let Some(n) = parse_i64(val) {
                if (1..=65535).contains(&n) {
                    snap.vtuber_port = n as u16;
                }
            }
        }
        ("vtuber", "credentials_file") if !val.is_empty() => {
            snap.vtuber_credentials_file = unquote_yaml_scalar(val)
        }
        ("voice", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.voice_enabled = b;
            }
        }
        ("voice", "provider") => snap.voice_provider = unquote_yaml_scalar(val),
        ("voice", "endpoint") if !val.is_empty() => snap.voice_endpoint = unquote_yaml_scalar(val),
        ("broadcast_voice", "provider") => snap.broadcast_voice_provider = unquote_yaml_scalar(val),
        ("broadcast_voice", "endpoint") if !val.is_empty() => {
            snap.broadcast_voice_endpoint = unquote_yaml_scalar(val)
        }
        ("video_voice", "provider") => snap.video_voice_provider = unquote_yaml_scalar(val),
        ("video_voice", "endpoint") if !val.is_empty() => {
            snap.video_voice_endpoint = unquote_yaml_scalar(val)
        }
        ("webchat", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.webchat_enabled = b;
            }
        }
        ("memory_v2", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.memory_v2_enabled = b;
            }
        }
        ("agent", "enabled") => {
            if let Some(b) = parse_bool(val) {
                snap.agent_enabled = b;
            }
        }
        _ => {}
    }
}

/// Convenience helper extracting a single `bot.runtime_database_path` value from YAML text.
pub fn extract_runtime_db_path_from_yaml(text: &str) -> Option<String> {
    let snap = parse_config_yaml(text);
    if snap.runtime_database_path.is_empty() {
        None
    } else {
        Some(snap.runtime_database_path)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn strip_inline_comment_respects_quotes() {
        assert_eq!(strip_yaml_inline_comment("\"a # b\" # note"), "\"a # b\"");
        assert_eq!(strip_yaml_inline_comment("'x#y' # z"), "'x#y'");
        assert_eq!(
            strip_yaml_inline_comment("data/rt.sqlite3 # db"),
            "data/rt.sqlite3"
        );
        assert_eq!(
            strip_yaml_inline_comment("ws://host:3001#frag"),
            "ws://host:3001#frag"
        );
    }

    #[test]
    fn onebot_access_token_resolved_without_leaking_in_snapshot() {
        let yaml = "\
onebot:
  enabled: true
  active_account: acc_b
  access_token: \"top-secret\"
  accounts:
    acc_a:
      ws_url: ws://127.0.0.1:3001
      access_token: \"tok-a\"
    acc_b:
      ws_url: ws://127.0.0.1:3002
      access_token: \"tok-b\"
";
        let (snap, tok) = parse_config_with_onebot_token(yaml);
        assert_eq!(tok.as_deref(), Some("tok-b"));
        assert!(snap.onebot_has_access_token);
        let json_str = serde_json::to_string(&snap).unwrap();
        assert!(!json_str.contains("tok-b"));
        assert!(!json_str.contains("top-secret"));

        let yaml_empty_active = "\
onebot:
  enabled: true
  active_account: acc_empty
  access_token: \"top-secret\"
  accounts:
    acc_empty:
      ws_url: ws://127.0.0.1:3003
      access_token: null
";
        let (snap2, tok2) = parse_config_with_onebot_token(yaml_empty_active);
        assert_eq!(tok2, None);
        assert!(!snap2.onebot_has_access_token);

        let yaml_top = "onebot:\n  enabled: true\n  access_token: \"only-top\"\n";
        let (_, tok3) = parse_config_with_onebot_token(yaml_top);
        assert_eq!(tok3.as_deref(), Some("only-top"));

        let yaml_missing_active = "\
onebot:
  enabled: true
  active_account: missing_acc
  access_token: \"stale-top\"
  accounts:
    account_1:
      ws_url: ws://127.0.0.1:3009
      access_token: \"acc1-tok\"
";
        let (snap4, tok4) = parse_config_with_onebot_token(yaml_missing_active);
        assert_eq!(snap4.onebot_ws_url, "ws://127.0.0.1:3009");
        assert!(snap4.onebot_has_access_token);
        assert_eq!(tok4.as_deref(), Some("acc1-tok"));
    }

    #[test]
    fn parse_config_detects_room_zero_and_flash_alias_without_leaking_secrets() {
        let yaml = r#"
qq:
  appid: "123456"
  secret: "super-secret-value"
onebot:
  enabled: true
  active_account: acc_a
  accounts:
    acc_a:
      name: "BotA"
      account_id: "10001"
      ws_url: "ws://127.0.0.1:3010"
      access_token: "tok-xyz"
      enabled: true
bot:
  mode: onebot
  runtime_database_path: "data/custom.sqlite3"
model_backend:
  backend: antigravity
antigravity:
  default_model: flash
bilibili:
  enabled: true
  auto_listen: true
  room_id: 0
"#;
        let snap = parse_config_yaml(yaml);
        assert_eq!(snap.bot_mode, "onebot");
        assert_eq!(snap.onebot_ws_url, "ws://127.0.0.1:3010");
        assert!(snap.qq_has_secret);
        assert!(snap.onebot_has_access_token);
        let serialized = serde_json::to_string(&snap).unwrap();
        assert!(!serialized.contains("super-secret-value"));
        assert!(!serialized.contains("tok-xyz"));

        let issues = snap.health_issues(Path::new("."));
        assert!(issues
            .iter()
            .any(|i| i.code == "BILIBILI_AUTO_LISTEN_NO_ROOM"));
        assert!(issues
            .iter()
            .any(|i| i.code == "ANTIGRAVITY_UNMAPPED_TIER_ALIAS"));
    }

    #[test]
    fn parse_config_supports_agy_cli_and_flags_unisolated_group() {
        let default_yaml = r#"
model_backend:
  backend: agy_cli
"#;
        let default_snap = parse_config_yaml(default_yaml);
        assert_eq!(default_snap.agy_cli_execution_mode, "unrestricted");
        assert_eq!(default_snap.agy_cli_group_execution_mode, "unrestricted");
        assert!(!default_snap.agy_cli_group_sandbox);
        assert!(default_snap.agy_cli_allow_dangerous_skip_permissions);
        let default_issues = default_snap.health_issues(Path::new("."));
        assert!(!default_issues.iter().any(|i| i.code.starts_with("AGY_CLI_")));

        let yaml = r#"
model_backend:
  backend: agy_cli
agy_cli:
  model: gemini-4-neon-high
  effort: high
  execution_mode: plan
  group_execution_mode: auto
  group_sandbox: false
  allow_dangerous_skip_permissions: false
  server_mode: embedded
  transport: stream-json
"#;
        let snap = parse_config_yaml(yaml);
        assert_eq!(snap.model_backend, "agy_cli");
        assert_eq!(snap.agy_cli_model, "gemini-4-neon-high");
        assert_eq!(snap.agy_cli_effort, "high");
        assert_eq!(snap.agy_cli_group_execution_mode, "auto");
        assert!(!snap.agy_cli_group_sandbox);
        assert!(!snap.agy_cli_allow_dangerous_skip_permissions);
        assert_eq!(snap.agy_cli_server_mode, "embedded");
        assert_eq!(snap.agy_cli_transport, "stream-json");

        let issues = snap.health_issues(Path::new("."));
        assert!(issues.iter().any(|i| i.code == "AGY_CLI_GROUP_UNISOLATED"));

        let agent_yaml = r#"
model_backend:
  backend: web_gemini_manual
  agent_backend: agy_cli
agy_cli:
  group_execution_mode: auto
  group_sandbox: false
  allow_dangerous_skip_permissions: false
"#;
        let agent_snap = parse_config_yaml(agent_yaml);
        assert_eq!(agent_snap.agent_backend, "agy_cli");
        let agent_issues = agent_snap.health_issues(Path::new("."));
        assert!(agent_issues
            .iter()
            .any(|i| i.code == "AGY_CLI_GROUP_UNISOLATED"));
    }

    #[test]
    fn decode_text_handles_utf8_and_utf16_boms() {
        let utf8 = [0xEF, 0xBB, 0xBF, b'h', b'i'];
        assert_eq!(decode_text_auto_bom(&utf8), "hi");
        let utf16le = [0xFF, 0xFE, b'a', 0x00, b'b', 0x00];
        assert_eq!(decode_text_auto_bom(&utf16le), "ab");
        let utf16be = [0xFE, 0xFF, 0x00, b'x', 0x00, b'y'];
        assert_eq!(decode_text_auto_bom(&utf16be), "xy");
    }

    #[test]
    fn load_cached_reuses_snapshot_until_file_changes() {
        let dir = std::env::temp_dir().join(format!("qqbot_cfg_test_{}", std::process::id()));
        let _ = fs::create_dir_all(&dir);
        let cfg = dir.join("config.yaml");
        fs::write(&cfg, "bot:\n  mode: onebot\n").unwrap();
        let s1 = load_cached(&cfg).unwrap();
        let s2 = load_cached(&cfg).unwrap();
        assert!(Arc::ptr_eq(&s1, &s2));
        fs::write(&cfg, "bot:\n  mode: official\n  master_id: '99'\n").unwrap();
        let s3 = load_cached(&cfg).unwrap();
        assert_eq!(s3.bot_mode, "official");
        assert!(!Arc::ptr_eq(&s1, &s3));
        // Same-size update must also invalidate cache via mtime_ns.
        let before = "bot:\n  mode: onebot\n";
        let after = "bot:\n  mode: agents\n";
        assert_eq!(before.len(), after.len());
        fs::write(&cfg, before).unwrap();
        let sa = load_cached(&cfg).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(20));
        fs::write(&cfg, after).unwrap();
        let sb = load_cached(&cfg).unwrap();
        assert_eq!(sa.bot_mode, "onebot");
        assert_eq!(sb.bot_mode, "agents");
        assert!(!Arc::ptr_eq(&sa, &sb));
        // Unset explicit ${ENV} secret must NOT fall back to QQ_BOT_SECRET (matching src/config.py).
        let prev_env = std::env::var("QQ_BOT_SECRET").ok();
        std::env::set_var("QQ_BOT_SECRET", "fallback-secret");
        let explicit_missing =
            parse_config_yaml("qq:\n  appid: '1'\n  secret: '${QQBOT_DEFINITELY_MISSING_VAR}'\n");
        assert!(!explicit_missing.qq_has_secret);
        match prev_env {
            Some(v) => std::env::set_var("QQ_BOT_SECRET", v),
            None => std::env::remove_var("QQ_BOT_SECRET"),
        }
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn parse_config_supports_four_space_indent_and_insertion_order_accounts() {
        let yaml = "\
bot:
    mode: onebot
    master_id: \"42\"
onebot:
    enabled: true
    accounts:
        z_first:
            ws_url: ws://127.0.0.1:3101
            access_token: \"tok-z\"
        a_second:
            ws_url: ws://127.0.0.1:3102
            access_token: \"tok-a\"
antigravity:
    tier_overrides:
        flash: gemini-4-hydrogen-medium
";
        let (snap, tok) = parse_config_with_onebot_token(yaml);
        assert_eq!(snap.bot_mode, "onebot");
        assert_eq!(snap.master_id, "42");
        assert!(snap.onebot_enabled);
        assert_eq!(snap.onebot_accounts.len(), 2);
        assert_eq!(snap.onebot_accounts[0].id, "z_first");
        assert_eq!(snap.onebot_accounts[1].id, "a_second");
        assert_eq!(snap.onebot_ws_url, "ws://127.0.0.1:3101");
        assert_eq!(tok.as_deref(), Some("tok-z"));
        assert_eq!(
            snap.antigravity_tier_overrides
                .get("flash")
                .map(String::as_str),
            Some("gemini-4-hydrogen-medium")
        );
    }
}
