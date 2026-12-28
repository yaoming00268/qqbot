//! Native Rust port of `gemini-web-worker` (`gemini-web-mcp`) primitives and client.
//!
//! Covers:
//! - Prompt humanization (`none` / `light` / `natural`) with fenced code, inline code,
//!   and URL protection plus optional `[GWM-<subtask_id>]` Google Drive export tagging.
//! - Human-like typing cadence & cubic Bézier pointer trajectory telemetry (deterministic
//!   for preview/testing, zero extra dependencies).
//! - Parallel subtask DAG validation (missing-dependency and cycle detection + topo sort).
//! - Authenticated loopback HTTP bridge client (`X-Bridge-Token`) for `gemini-web-mcp.exe`
//!   with silent background daemon auto-start (`CREATE_NO_WINDOW`).

use crate::lifecycle;
use crate::net;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::env;
use std::fs;
use std::io::{self, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::OnceLock;
use std::thread;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum HumanizeMode {
    None,
    #[default]
    Light,
    Natural,
}

impl HumanizeMode {
    pub fn parse(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "none" | "off" | "raw" => Some(Self::None),
            "light" => Some(Self::Light),
            "natural" | "full" => Some(Self::Natural),
            _ => None,
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::None => "none",
            Self::Light => "light",
            Self::Natural => "natural",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum TypingPreset {
    #[default]
    Paste,
    Natural,
    Careful,
    Brisk,
    Stealth,
}

struct TypingParams {
    base_cpm: u32,
    jitter: f64,
    punct_ms: (u64, u64),
    sentence_ms: (u64, u64),
    newline_ms: (u64, u64),
    think_prob: f64,
    think_ms: (u64, u64),
    typo_prob: f64,
    pre_submit_ms: (u64, u64),
    bezier_steps: usize,
}

impl TypingPreset {
    pub fn parse(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "paste" | "" => Some(Self::Paste),
            "natural" => Some(Self::Natural),
            "careful" | "slow" => Some(Self::Careful),
            "brisk" | "fast" => Some(Self::Brisk),
            "stealth" => Some(Self::Stealth),
            _ => None,
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Paste => "paste",
            Self::Natural => "natural",
            Self::Careful => "careful",
            Self::Brisk => "brisk",
            Self::Stealth => "stealth",
        }
    }

    fn params(&self) -> TypingParams {
        match self {
            Self::Paste => TypingParams {
                base_cpm: 1200,
                jitter: 0.12,
                punct_ms: (20, 60),
                sentence_ms: (30, 80),
                newline_ms: (20, 60),
                think_prob: 0.0,
                think_ms: (0, 0),
                typo_prob: 0.0,
                pre_submit_ms: (120, 260),
                bezier_steps: 10,
            },
            Self::Natural => TypingParams {
                base_cpm: 300,
                jitter: 0.42,
                punct_ms: (190, 480),
                sentence_ms: (360, 860),
                newline_ms: (550, 1280),
                think_prob: 0.045,
                think_ms: (420, 1550),
                typo_prob: 0.015,
                pre_submit_ms: (650, 1750),
                bezier_steps: 14,
            },
            Self::Careful => TypingParams {
                base_cpm: 210,
                jitter: 0.36,
                punct_ms: (260, 620),
                sentence_ms: (480, 1100),
                newline_ms: (680, 1500),
                think_prob: 0.065,
                think_ms: (550, 1900),
                typo_prob: 0.008,
                pre_submit_ms: (900, 2200),
                bezier_steps: 18,
            },
            Self::Brisk => TypingParams {
                base_cpm: 460,
                jitter: 0.30,
                punct_ms: (120, 300),
                sentence_ms: (220, 520),
                newline_ms: (320, 760),
                think_prob: 0.020,
                think_ms: (240, 820),
                typo_prob: 0.008,
                pre_submit_ms: (350, 900),
                bezier_steps: 10,
            },
            Self::Stealth => TypingParams {
                base_cpm: 240,
                jitter: 0.48,
                punct_ms: (240, 640),
                sentence_ms: (460, 1180),
                newline_ms: (650, 1600),
                think_prob: 0.070,
                think_ms: (600, 2400),
                typo_prob: 0.022,
                pre_submit_ms: (1100, 2800),
                bezier_steps: 20,
            },
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "snake_case")]
pub enum DriveOutputMode {
    Off,
    #[default]
    Auto,
    Force,
}

impl DriveOutputMode {
    pub fn parse(s: &str) -> Option<Self> {
        match s.trim().to_ascii_lowercase().as_str() {
            "off" | "none" | "false" | "disabled" => Some(Self::Off),
            "auto" => Some(Self::Auto),
            "force" | "on" | "true" | "required" => Some(Self::Force),
            _ => None,
        }
    }

    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::Auto => "auto",
            Self::Force => "force",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DriveSettings {
    pub enabled: bool,
    pub auto_threshold_chars: usize,
    pub default_export_format: String,
    pub folder_name: String,
}

impl Default for DriveSettings {
    fn default() -> Self {
        Self {
            enabled: true,
            auto_threshold_chars: 16_000,
            default_export_format: "md".to_string(),
            folder_name: "GeminiWebMCP-Outputs".to_string(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HumanizedPrompt {
    pub original: String,
    pub output: String,
    pub mode: HumanizeMode,
    pub drive_injected: bool,
    pub drive_artifact_tag: Option<String>,
    pub changes_applied: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TypingTelemetry {
    pub total_chars: usize,
    pub estimated_duration_ms: u64,
    pub key_events: usize,
    pub ime_chunks: usize,
    pub pause_count: usize,
    pub typo_corrections: usize,
    pub delay_samples_ms: Vec<u64>,
    pub pointer_path: Vec<(f64, f64)>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WorkerDaemonInfo {
    pub pid: u32,
    pub host: String,
    pub port: u16,
    pub token: String,
    #[serde(default)]
    pub started_at: String,
    #[serde(default)]
    pub driver_kind: String,
}

#[derive(Debug, Clone)]
struct XorShift64(u64);

impl XorShift64 {
    fn new(seed: u64) -> Self {
        Self(if seed == 0 {
            0x9E37_79B9_7F4A_7C15
        } else {
            seed
        })
    }

    fn next_u64(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        self.0 = x;
        x
    }

    fn f64(&mut self) -> f64 {
        ((self.next_u64() >> 11) as f64) / ((1u64 << 53) as f64)
    }

    fn range_u64(&mut self, lo: u64, hi: u64) -> u64 {
        if hi <= lo {
            return lo;
        }
        lo + (self.next_u64() % (hi - lo + 1))
    }
}

fn protect_segments(input: &str) -> (String, Vec<String>) {
    static RE_FENCED: OnceLock<Regex> = OnceLock::new();
    static RE_INLINE: OnceLock<Regex> = OnceLock::new();
    static RE_URL: OnceLock<Regex> = OnceLock::new();

    let re_fenced = RE_FENCED.get_or_init(|| Regex::new(r"(?s)```.*?```").expect("regex"));
    let re_inline = RE_INLINE.get_or_init(|| Regex::new(r"`[^`\n]+`").expect("regex"));
    let re_url = RE_URL.get_or_init(|| {
        Regex::new(r"https?://[^\s\)\]>]+?[^\s\)\]>.,;。，；！？]").expect("regex")
    });

    let mut saved = Vec::new();
    let replace = |re: &Regex, src: &str, store: &mut Vec<String>| -> String {
        re.replace_all(src, |caps: &regex::Captures| {
            let idx = store.len();
            store.push(caps[0].to_string());
            format!("\u{0000}SEG{idx}\u{0000}")
        })
        .into_owned()
    };

    let s1 = replace(re_fenced, input, &mut saved);
    let s2 = replace(re_inline, &s1, &mut saved);
    let s3 = replace(re_url, &s2, &mut saved);
    (s3, saved)
}

fn restore_segments(mut text: String, saved: &[String]) -> String {
    for (idx, val) in saved.iter().enumerate().rev() {
        text = text.replace(&format!("\u{0000}SEG{idx}\u{0000}"), val);
    }
    text
}

fn detect_chinese(text: &str) -> bool {
    let cjk = text
        .chars()
        .filter(|c| ('\u{4E00}'..='\u{9FFF}').contains(c))
        .count();
    let alpha = text.chars().filter(|c| c.is_ascii_alphabetic()).count();
    cjk >= 4 || (cjk > 0 && cjk * 3 >= alpha)
}

fn is_cjk(c: char) -> bool {
    matches!(
        c,
        '\u{3040}'..='\u{30FF}'
            | '\u{3400}'..='\u{4DBF}'
            | '\u{4E00}'..='\u{9FFF}'
            | '\u{F900}'..='\u{FAFF}'
            | '\u{AC00}'..='\u{D7AF}'
    )
}

fn should_inject_drive(
    raw_prompt: &str,
    expected_format: Option<&str>,
    drive_mode: DriveOutputMode,
    cfg: &DriveSettings,
) -> bool {
    if !cfg.enabled {
        return false;
    }
    match drive_mode {
        DriveOutputMode::Off => false,
        DriveOutputMode::Force => true,
        DriveOutputMode::Auto => {
            let lower = raw_prompt.to_ascii_lowercase();
            const HINTS: &[&str] = &[
                "google drive",
                "谷歌云",
                "云盘",
                "export to docs",
                "export to google",
                "导出到文档",
                "long report",
                "full codebase",
                "完整报告",
                "完整文档",
                "架构文档",
                "长文档",
                "完整代码",
                "完整实现",
                "万字",
                "大量输出",
                "complete specification",
                "full specification",
                "detailed report",
            ];
            if HINTS
                .iter()
                .any(|h| lower.contains(h) || raw_prompt.contains(h))
            {
                return true;
            }
            if raw_prompt.chars().count() >= cfg.auto_threshold_chars {
                return true;
            }
            if let Some(fmt) = expected_format {
                let fl = fmt.to_ascii_lowercase();
                if fl.contains("gdoc") || fl.contains("drive") || fl.contains("long") {
                    return true;
                }
            }
            false
        }
    }
}

/// Humanizes a subtask prompt without corrupting code fences, inline code, or URLs.
pub fn humanize_prompt(
    raw: &str,
    mode: HumanizeMode,
    drive_mode: DriveOutputMode,
    drive_cfg: &DriveSettings,
    subtask_id: &str,
    expected_format: Option<&str>,
    drive_folder_id: Option<&str>,
) -> HumanizedPrompt {
    static RE_RULE: OnceLock<Regex> = OnceLock::new();
    static RE_HEADER: OnceLock<Regex> = OnceLock::new();
    static RE_XML: OnceLock<Regex> = OnceLock::new();
    static RE_MULTI_NL: OnceLock<Regex> = OnceLock::new();

    let re_rule = RE_RULE.get_or_init(|| Regex::new(r"(?m)^\s*[-=*_]{4,}\s*$").expect("regex"));
    let re_header = RE_HEADER.get_or_init(|| Regex::new(r"(?m)^#{1,6}\s+").expect("regex"));
    let re_xml = RE_XML.get_or_init(|| {
        Regex::new(r"(?im)</?(?:task|subtask|instructions?|system|context|constraints?|output_format|requirements?|prompt)(?:\s+[^>]*)?>")
            .expect("regex")
    });
    let re_multi_nl = RE_MULTI_NL.get_or_init(|| Regex::new(r"\n{3,}").expect("regex"));

    let mut changes = Vec::new();
    let is_zh = detect_chinese(raw);
    let mut working = match mode {
        HumanizeMode::None => raw.trim().to_string(),
        HumanizeMode::Light | HumanizeMode::Natural => {
            let (protected, saved) = protect_segments(raw);
            let mut text = protected;
            let no_rules = re_rule.replace_all(&text, "");
            if no_rules != text {
                changes.push("removed decorative separator lines".to_string());
                text = no_rules.into_owned();
            }
            let no_xml = re_xml.replace_all(&text, "");
            if no_xml != text {
                changes.push("removed robotic XML wrapper tags".to_string());
                text = no_xml.into_owned();
            }
            if mode == HumanizeMode::Natural {
                let no_hdr =
                    re_header.replace_all(&text, if is_zh { "关于" } else { "Regarding " });
                if no_hdr != text {
                    changes.push("softened markdown headings".to_string());
                    text = no_hdr.into_owned();
                }
            }
            let collapsed = re_multi_nl.replace_all(&text, "\n\n").trim().to_string();
            if collapsed != text.trim() {
                changes.push("normalized excess blank lines".to_string());
            }
            let mut restored = restore_segments(collapsed, &saved);
            if mode == HumanizeMode::Natural && !restored.is_empty() {
                let opener = if is_zh {
                    "麻烦帮我处理下面这件事：\n\n"
                } else {
                    "Could you help me with the following?\n\n"
                };
                if !restored.starts_with("麻烦")
                    && !restored.to_ascii_lowercase().starts_with("could you")
                {
                    restored = format!("{opener}{restored}");
                    changes.push("added conversational opener".to_string());
                }
            }
            restored
        }
    };

    let drive_injected = should_inject_drive(raw, expected_format, drive_mode, drive_cfg);
    let drive_artifact_tag = if drive_injected {
        let clean_id: String = subtask_id
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || *c == '-' || *c == '_')
            .take(36)
            .collect();
        let tag = if clean_id.is_empty() {
            "GWM-task".to_string()
        } else if clean_id.starts_with("GWM-") {
            clean_id
        } else {
            format!("GWM-{clean_id}")
        };
        let fmt = expected_format
            .filter(|s| !s.trim().is_empty())
            .unwrap_or(&drive_cfg.default_export_format);
        let folder_hint = drive_folder_id
            .filter(|s| !s.trim().is_empty())
            .map(|fid| format!("（目标文件夹 ID: {fid}）"))
            .unwrap_or_default();
        let note = if is_zh {
            format!(
                "\n\n如果产出篇幅较长，请将完整结果导出或保存到 Google 云端硬盘（建议格式 {fmt}）{folder_hint}，并在标题或文件名中包含标记 [{tag}]，同时在对话里简要给出要点和文件链接。"
            )
        } else {
            format!(
                "\n\nIf the deliverable is long, please export or save the full result to Google Drive (format: {fmt}), include tag [{tag}] in the title or filename, and share a brief summary plus the Drive link here."
            )
        };
        working.push_str(&note);
        changes.push(format!("injected Google Drive export hint [{tag}]"));
        Some(tag)
    } else {
        None
    };

    HumanizedPrompt {
        original: raw.to_string(),
        output: working,
        mode,
        drive_injected,
        drive_artifact_tag,
        changes_applied: changes,
    }
}

/// Computes human-like typing cadence & cubic Bézier pointer trajectory telemetry.
pub fn build_typing_telemetry(text: &str, preset: TypingPreset, seed: u64) -> TypingTelemetry {
    let TypingParams {
        base_cpm,
        jitter,
        punct_ms,
        sentence_ms,
        newline_ms,
        think_prob,
        think_ms,
        typo_prob,
        pre_submit_ms,
        bezier_steps,
    } = preset.params();
    let mut rng = XorShift64::new(seed);
    let base_ms = 60_000.0 / (base_cpm.max(60) as f64);

    let mut total_ms = 0u64;
    let mut key_events = 0usize;
    let mut ime_chunks = 0usize;
    let mut pause_count = 0usize;
    let mut typo_corrections = 0usize;
    let mut delay_samples_ms = Vec::new();
    let mut in_fence = false;

    let chars: Vec<char> = text.chars().collect();
    let mut i = 0usize;
    while i < chars.len() {
        let ch = chars[i];
        if i + 2 < chars.len() && chars[i] == '`' && chars[i + 1] == '`' && chars[i + 2] == '`' {
            in_fence = !in_fence;
        }
        let u = (rng.f64() + rng.f64() + rng.f64()) / 3.0;
        let centered = (u - 0.5) * 2.0;
        let factor = if centered >= 0.0 {
            1.0 + centered * jitter * 1.45
        } else {
            (1.0 + centered * jitter * 0.72).max(0.32)
        };
        let d = (base_ms * factor).round().clamp(28.0, 1400.0) as u64;

        if is_cjk(ch) {
            let chunk = rng.range_u64(1, 4) as usize;
            let mut step = 1usize;
            while i + step < chars.len() && step < chunk && is_cjk(chars[i + step]) {
                step += 1;
            }
            let compose_ms = d + rng.range_u64(130, 390);
            total_ms = total_ms.saturating_add(compose_ms);
            key_events += step;
            ime_chunks += 1;
            if delay_samples_ms.len() < 80 {
                delay_samples_ms.push(compose_ms);
            }
            i += step;
            continue;
        }

        if ch == '\n' {
            let p = rng.range_u64(newline_ms.0, newline_ms.1);
            total_ms = total_ms.saturating_add(p);
            key_events += 1;
            pause_count += 1;
            if delay_samples_ms.len() < 80 {
                delay_samples_ms.push(p);
            }
            i += 1;
            continue;
        }

        if !in_fence && ch.is_ascii_alphabetic() && rng.f64() < typo_prob {
            let fix = d + rng.range_u64(90, 220);
            total_ms = total_ms.saturating_add(fix * 2);
            key_events += 2;
            typo_corrections += 1;
        }

        total_ms = total_ms.saturating_add(d);
        key_events += 1;
        if delay_samples_ms.len() < 80 {
            delay_samples_ms.push(d);
        }

        if matches!(ch, '.' | '?' | '!' | '。' | '？' | '！') {
            let p = rng.range_u64(sentence_ms.0, sentence_ms.1);
            total_ms = total_ms.saturating_add(p);
            pause_count += 1;
        } else if matches!(ch, ',' | ';' | ':' | '，' | '；' | '：' | '、') {
            let p = rng.range_u64(punct_ms.0, punct_ms.1);
            total_ms = total_ms.saturating_add(p);
            pause_count += 1;
        } else if ch == ' ' && rng.f64() < think_prob {
            let p = rng.range_u64(think_ms.0, think_ms.1);
            total_ms = total_ms.saturating_add(p);
            pause_count += 1;
        }
        i += 1;
    }

    let pre = rng.range_u64(pre_submit_ms.0, pre_submit_ms.1);
    total_ms = total_ms.saturating_add(pre);

    // Generate normalized cubic Bézier pointer trajectory from rest -> composer.
    let (x0, y0) = (0.12 + rng.f64() * 0.2, 0.22 + rng.f64() * 0.35);
    let (x3, y3) = (0.48 + rng.f64() * 0.14, 0.80 + rng.f64() * 0.08);
    let (x1, y1) = (
        x0 + (x3 - x0) * 0.32 + (rng.f64() - 0.5) * 0.12,
        y0 + (y3 - y0) * 0.15,
    );
    let (x2, y2) = (
        x0 + (x3 - x0) * 0.72 + (rng.f64() - 0.5) * 0.10,
        y0 + (y3 - y0) * 0.82,
    );
    let steps = bezier_steps.max(4);
    let mut pointer_path = Vec::with_capacity(steps + 1);
    for s in 0..=steps {
        let t = (s as f64) / (steps as f64);
        let mt = 1.0 - t;
        let x = mt * mt * mt * x0 + 3.0 * mt * mt * t * x1 + 3.0 * mt * t * t * x2 + t * t * t * x3;
        let y = mt * mt * mt * y0 + 3.0 * mt * mt * t * y1 + 3.0 * mt * t * t * y2 + t * t * t * y3;
        pointer_path.push(((x * 1000.0).round() / 1000.0, (y * 1000.0).round() / 1000.0));
    }

    TypingTelemetry {
        total_chars: chars.len(),
        estimated_duration_ms: total_ms,
        key_events,
        ime_chunks,
        pause_count,
        typo_corrections,
        delay_samples_ms,
        pointer_path,
    }
}

/// Validates a batch of subtasks as a DAG (unique IDs, known dependencies, acyclic).
/// Returns the topological execution order of `subtask_id`s.
pub fn validate_dag(subtasks: &[Value]) -> Result<Vec<String>, String> {
    if subtasks.is_empty() {
        return Err("subtasks 列表不能为空。".to_string());
    }
    let mut ids = Vec::with_capacity(subtasks.len());
    let mut deps_map: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut seen = BTreeSet::new();

    for (idx, item) in subtasks.iter().enumerate() {
        let obj = item
            .as_object()
            .ok_or_else(|| format!("subtasks[{idx}] 必须是 JSON 对象。"))?;
        let prompt = obj
            .get("prompt")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        if prompt.is_empty() {
            return Err(format!("subtasks[{idx}].prompt 不能为空。"));
        }
        let sid = obj
            .get("subtask_id")
            .and_then(|v| v.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(String::from)
            .unwrap_or_else(|| format!("subtask_{}", idx + 1));
        if !seen.insert(sid.clone()) {
            return Err(format!("重复的 subtask_id: {sid}"));
        }
        let deps: Vec<String> = obj
            .get("depends_on")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter_map(|v| {
                        v.as_str()
                            .map(str::trim)
                            .filter(|s| !s.is_empty())
                            .map(String::from)
                    })
                    .collect()
            })
            .unwrap_or_default();
        deps_map.insert(sid.clone(), deps);
        ids.push(sid);
    }

    for (sid, deps) in &deps_map {
        for dep in deps {
            if !seen.contains(dep) {
                return Err(format!("子任务 '{sid}' 依赖不存在的 subtask_id: '{dep}'"));
            }
            if dep == sid {
                return Err(format!("子任务 '{sid}' 不能依赖自身。"));
            }
        }
    }

    // 3-color DFS topological sort + cycle detection.
    let mut state: BTreeMap<String, u8> = BTreeMap::new();
    let mut order = Vec::with_capacity(ids.len());

    fn visit(
        node: &str,
        deps_map: &BTreeMap<String, Vec<String>>,
        state: &mut BTreeMap<String, u8>,
        order: &mut Vec<String>,
    ) -> Result<(), String> {
        match state.get(node).copied().unwrap_or(0) {
            1 => return Err(format!("检测到子任务 DAG 循环依赖，涉及节点: '{node}'")),
            2 => return Ok(()),
            _ => {}
        }
        state.insert(node.to_string(), 1);
        if let Some(deps) = deps_map.get(node) {
            for d in deps {
                visit(d, deps_map, state, order)?;
            }
        }
        state.insert(node.to_string(), 2);
        order.push(node.to_string());
        Ok(())
    }

    for id in &ids {
        visit(id, &deps_map, &mut state, &mut order)?;
    }
    Ok(order)
}

/// Resolves the `gemini-web-mcp.exe` binary path using explicit config, env, skill record, and defaults.
pub fn resolve_binary(explicit: Option<&str>) -> Option<PathBuf> {
    if let Some(p) = explicit.map(str::trim).filter(|s| !s.is_empty()) {
        let pb = PathBuf::from(p);
        if pb.is_file() {
            return Some(pb);
        }
    }
    if let Ok(env_bin) = env::var("GEMINI_WEB_MCP_BIN") {
        let pb = PathBuf::from(env_bin.trim());
        if pb.is_file() {
            return Some(pb);
        }
    }
    if let Ok(profile) = env::var("USERPROFILE") {
        let bin_txt = PathBuf::from(&profile)
            .join(".gemini")
            .join("config")
            .join("skills")
            .join("gemini-web-worker")
            .join("bin-path.txt");
        if let Ok(raw) = fs::read_to_string(bin_txt) {
            let pb = PathBuf::from(raw.trim().trim_start_matches('\u{feff}'));
            if pb.is_file() {
                return Some(pb);
            }
        }
    }
    if let Ok(local) = env::var("LOCALAPPDATA") {
        let pb = PathBuf::from(local)
            .join("gemini-web-mcp")
            .join("gemini-web-mcp.exe");
        if pb.is_file() {
            return Some(pb);
        }
    }
    if let Ok(path_var) = env::var("PATH") {
        let exe_name = if cfg!(windows) {
            "gemini-web-mcp.exe"
        } else {
            "gemini-web-mcp"
        };
        for dir in env::split_paths(&path_var) {
            let pb = dir.join(exe_name);
            if pb.is_file() {
                return Some(pb);
            }
        }
    }
    None
}

/// Resolves the `gemini-web-mcp` data directory (`daemon.json` location).
pub fn resolve_data_dir(explicit: Option<&str>) -> PathBuf {
    if let Some(p) = explicit.map(str::trim).filter(|s| !s.is_empty()) {
        return PathBuf::from(p);
    }
    if let Ok(env_dir) = env::var("GWM_DATA_DIR") {
        let t = env_dir.trim();
        if !t.is_empty() {
            return PathBuf::from(t);
        }
    }
    if cfg!(windows) {
        if let Ok(local) = env::var("LOCALAPPDATA") {
            return PathBuf::from(local).join("gemini-web-mcp");
        }
    } else if let Ok(home) = env::var("HOME") {
        return PathBuf::from(home).join(".local/share/gemini-web-mcp");
    }
    PathBuf::from("data/gemini_web_worker")
}

/// Reads `<data_dir>/daemon.json` and verifies the daemon PID is alive.
pub fn read_live_daemon_info(data_dir: &Path) -> Option<WorkerDaemonInfo> {
    let path = data_dir.join("daemon.json");
    let raw = fs::read_to_string(path).ok()?;
    let info: WorkerDaemonInfo = serde_json::from_str(&raw).ok()?;
    if info.pid > 0 && info.port > 0 && !info.token.is_empty() && lifecycle::is_pid_alive(info.pid)
    {
        Some(info)
    } else {
        None
    }
}

/// Client for communicating with the local `gemini-web-mcp` loopback HTTP bridge.
#[derive(Debug, Clone)]
pub struct WebWorkerClient {
    pub binary: Option<PathBuf>,
    pub data_dir: PathBuf,
}

impl WebWorkerClient {
    pub fn discover(binary_override: Option<&str>, data_dir_override: Option<&str>) -> Self {
        Self {
            binary: resolve_binary(binary_override),
            data_dir: resolve_data_dir(data_dir_override),
        }
    }

    pub fn live_daemon(&self) -> Option<WorkerDaemonInfo> {
        read_live_daemon_info(&self.data_dir)
    }

    /// Starts the hidden `gemini-web-mcp daemon` if not already running.
    pub fn ensure_daemon(&self, timeout: Duration) -> Result<WorkerDaemonInfo, String> {
        if let Some(info) = self.live_daemon() {
            return Ok(info);
        }
        let bin = self
            .binary
            .as_ref()
            .ok_or_else(|| "未找到 gemini-web-mcp.exe，请设置 GEMINI_WEB_MCP_BIN 或在 config.yaml 配置 gemini_web_worker.binary_path。".to_string())?;
        let mut cmd = Command::new(bin);
        cmd.arg("daemon")
            .env("GWM_DATA_DIR", &self.data_dir)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            cmd.creation_flags(CREATE_NO_WINDOW);
        }
        let mut child = cmd
            .spawn()
            .map_err(|e| format!("拉起 gemini-web-mcp daemon 失败: {e}"))?;

        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Ok(Some(status)) = child.try_wait() {
                return Err(format!("gemini-web-mcp daemon 启动后立即退出: {status}"));
            }
            if let Some(info) = self.live_daemon() {
                if net::probe_tcp_blocking(&info.host, info.port, Duration::from_millis(120)) {
                    let _ = thread::Builder::new()
                        .name("gwm-daemon-reap".to_string())
                        .spawn(move || {
                            let _ = child.wait();
                        });
                    return Ok(info);
                }
            }
            thread::sleep(Duration::from_millis(120));
        }
        let _ = thread::Builder::new()
            .name("gwm-daemon-reap".to_string())
            .spawn(move || {
                let _ = child.wait();
            });
        Err("等待 gemini-web-mcp daemon 启动超时。".to_string())
    }

    /// Synchronous loopback HTTP/1.1 JSON call authenticated with `X-Bridge-Token`.
    pub fn call_blocking(
        &self,
        method: &str,
        path: &str,
        body: Option<&Value>,
        auto_start: bool,
        timeout: Duration,
    ) -> Result<Value, String> {
        let method_upper = method.trim().to_ascii_uppercase();
        net::validate_http_component("method", &method_upper).map_err(|e| e.to_string())?;
        net::validate_http_component("path", path).map_err(|e| e.to_string())?;

        let info = if auto_start {
            self.ensure_daemon(Duration::from_secs(12))?
        } else {
            self.live_daemon()
                .ok_or_else(|| "gemini-web-mcp 后台守护未运行。".to_string())?
        };
        let host = if info.host == "localhost" {
            "127.0.0.1".to_string()
        } else {
            info.host.clone()
        };
        net::validate_http_component("host", &host).map_err(|e| e.to_string())?;
        net::validate_http_component("X-Bridge-Token", &info.token).map_err(|e| e.to_string())?;

        let addr_str = if host.contains(':') && !host.starts_with('[') {
            format!("[{host}]:{}", info.port)
        } else {
            format!("{host}:{}", info.port)
        };
        let addr: SocketAddr = addr_str
            .parse()
            .map_err(|e| format!("无效桥接地址 {addr_str}: {e}"))?;
        let mut stream = TcpStream::connect_timeout(&addr, Duration::from_secs(3))
            .map_err(|e| format!("连接 gemini-web-mcp 失败 ({addr}): {e}"))?;
        let _ = stream.set_read_timeout(Some(timeout));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(15)));

        let body_bytes = match body {
            Some(v) => serde_json::to_vec(v).map_err(|e| e.to_string())?,
            None => Vec::new(),
        };
        let mut req = format!(
            "{method_upper} {path} HTTP/1.1\r\nHost: {host}:{}\r\nX-Bridge-Token: {}\r\nAccept: application/json\r\nConnection: close\r\n",
            info.port, info.token
        );
        if !body_bytes.is_empty() || matches!(method_upper.as_str(), "POST" | "PUT" | "PATCH") {
            req.push_str(&format!(
                "Content-Type: application/json\r\nContent-Length: {}\r\n",
                body_bytes.len()
            ));
        }
        req.push_str("\r\n");
        stream
            .write_all(req.as_bytes())
            .and_then(|_| {
                if body_bytes.is_empty() {
                    Ok(())
                } else {
                    stream.write_all(&body_bytes)
                }
            })
            .map_err(|e| format!("发送请求到 gemini-web-mcp 失败: {e}"))?;

        const MAX_RESP: usize = 16 * 1024 * 1024;
        let (status, raw) = net::read_http_response_sync(&mut stream, MAX_RESP)
            .map_err(|e| format!("读取 gemini-web-mcp 响应失败: {e}"))?;
        let parsed = serde_json::from_slice::<Value>(&raw);
        if status >= 400 {
            let detail = match &parsed {
                Ok(v) => v
                    .get("error")
                    .or_else(|| v.get("message"))
                    .or_else(|| v.get("detail"))
                    .and_then(|x| x.as_str())
                    .map(str::to_string)
                    .unwrap_or_else(|| String::from_utf8_lossy(&raw).trim().to_string()),
                Err(_) => String::from_utf8_lossy(&raw).trim().to_string(),
            };
            return Err(format!("gemini-web-mcp HTTP {status}: {detail}"));
        }
        parsed.map_err(|e| format!("解析 gemini-web-mcp 响应 JSON 失败: {e}"))
    }

    /// Polls `/api/wait` in <=55s slices whenever `gemini-web-mcp` returns `next_action == "poll_wait"` or `wait_capped == true`.
    pub fn poll_wait_if_capped_blocking(
        &self,
        initial: Value,
        total_timeout: Duration,
    ) -> Result<Value, String> {
        let mut res = initial;
        let deadline = Instant::now() + total_timeout.max(Duration::from_secs(10));
        while Instant::now() < deadline {
            let data = res
                .get("data")
                .filter(|v| v.is_object())
                .unwrap_or(&res);
            let next_action = data
                .get("next_action")
                .or_else(|| res.get("next_action"))
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            let wait_capped = data
                .get("wait_capped")
                .or_else(|| res.get("wait_capped"))
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let completed = data
                .get("completed")
                .or_else(|| res.get("completed"))
                .and_then(|v| v.as_bool());
            if completed == Some(true) || next_action == "done" {
                break;
            }
            let fallback_rec = data
                .get("fallback")
                .or_else(|| res.get("fallback"))
                .and_then(|f| f.get("fallback_recommended"))
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            if fallback_rec {
                break;
            }
            let state = data
                .get("state")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            if matches!(
                state.as_str(),
                "completed"
                    | "done"
                    | "failed"
                    | "rate_limited"
                    | "login_required"
                    | "challenge_required"
                    | "deleted"
            ) {
                break;
            }
            if next_action != "poll_wait" && !wait_capped {
                break;
            }
            let conv_id = data
                .get("conv_id")
                .and_then(|v| v.as_str())
                .or_else(|| {
                    data.get("conversation")
                        .and_then(|c| c.get("conv_id"))
                        .and_then(|v| v.as_str())
                })
                .unwrap_or("")
                .trim()
                .to_string();
            if conv_id.is_empty() {
                break;
            }
            let rem_secs = deadline
                .saturating_duration_since(Instant::now())
                .as_secs()
                .clamp(5, 55);
            let body = json!({"conv_id": conv_id, "timeout_secs": rem_secs});
            res = self.call_blocking(
                "POST",
                "/api/wait",
                Some(&body),
                false,
                Duration::from_secs(rem_secs + 15),
            )?;
        }
        Ok(res)
    }

    /// Normalizes convenience `attachments` (string paths), `images`, and `drive_files`
    /// into `gemini-web-mcp`'s `AttachmentSpec` object array (`{"kind": "file"|"image"|"drive", ...}`).
    pub fn normalize_subtask_attachments(body: &mut Value) {
        let Some(obj) = body.as_object_mut() else {
            return;
        };
        let raw_attachments = obj.remove("attachments");
        let raw_images = obj.remove("images");
        let raw_drive = obj.remove("drive_files");
        if raw_attachments.is_none() && raw_images.is_none() && raw_drive.is_none() {
            return;
        }
        let mut specs: Vec<Value> = Vec::new();
        let mut push_items = |val: Option<Value>, default_kind: &str| {
            let Some(Value::Array(items)) = val else {
                return;
            };
            for item in items {
                match item {
                    Value::Object(mut m) => {
                        if !m.contains_key("kind") {
                            m.insert("kind".to_string(), json!(default_kind));
                        }
                        if !m.is_empty() {
                            specs.push(Value::Object(m));
                        }
                    }
                    Value::String(s) => {
                        let trimmed = s.trim();
                        if trimmed.is_empty() {
                            continue;
                        }
                        if default_kind == "drive" || default_kind == "drive_link" {
                            specs.push(json!({"kind": default_kind, "drive_url": trimmed}));
                        } else {
                            specs.push(json!({"kind": default_kind, "path": trimmed}));
                        }
                    }
                    _ => {}
                }
            }
        };
        push_items(raw_attachments, "file");
        push_items(raw_images, "image");
        push_items(raw_drive, "drive");
        if !specs.is_empty() {
            obj.insert("attachments".to_string(), Value::Array(specs));
        }
    }

    fn dispatch_waitable_call(
        &self,
        path: &str,
        params: &Value,
        auto_start: bool,
        timeout: Duration,
    ) -> Result<Value, String> {
        let want_wait = path == "/api/wait"
            || params
                .get("wait")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
        let requested_secs = params
            .get("wait_timeout_secs")
            .or_else(|| params.get("timeout_secs"))
            .and_then(|v| v.as_u64())
            .unwrap_or_else(|| timeout.as_secs().clamp(5, 1800));
        let mut body = params.clone();
        if want_wait {
            let step_secs = requested_secs.clamp(5, 55);
            if let Some(obj) = body.as_object_mut() {
                if path == "/api/wait" {
                    obj.insert("timeout_secs".to_string(), json!(step_secs));
                } else {
                    obj.insert("wait_timeout_secs".to_string(), json!(step_secs));
                }
            }
        }
        let step_http_timeout = if want_wait {
            Duration::from_secs(requested_secs.clamp(5, 55) + 15)
        } else {
            timeout
        };
        let initial = self.call_blocking("POST", path, Some(&body), auto_start, step_http_timeout)?;
        if want_wait && requested_secs > 55 {
            self.poll_wait_if_capped_blocking(initial, Duration::from_secs(requested_secs))
        } else {
            Ok(initial)
        }
    }

    /// Dispatches a standard `web_worker` action shared across Studio, MCP, and CLI.
    pub fn dispatch_action(
        &self,
        action: &str,
        params: &Value,
        timeout: Duration,
    ) -> Result<Value, (Option<&'static str>, String)> {
        match action {
            "status" => Ok(self.status_blocking()),
            "preview" => {
                let prompt = params.get("prompt").and_then(|v| v.as_str()).unwrap_or("");
                if prompt.trim().is_empty() {
                    return Err((None, "prompt 不能为空。".to_string()));
                }
                let hmode = params
                    .get("humanize_mode")
                    .and_then(|v| v.as_str())
                    .and_then(HumanizeMode::parse)
                    .unwrap_or_default();
                let preset = params
                    .get("typing_preset")
                    .and_then(|v| v.as_str())
                    .and_then(TypingPreset::parse)
                    .unwrap_or_default();
                let dmode = params
                    .get("drive_output")
                    .and_then(|v| v.as_str())
                    .and_then(DriveOutputMode::parse)
                    .unwrap_or_default();
                let sid = params
                    .get("subtask_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("preview");
                let humanized = humanize_prompt(
                    prompt,
                    hmode,
                    dmode,
                    &DriveSettings::default(),
                    sid,
                    params
                        .get("expected_output_format")
                        .and_then(|v| v.as_str()),
                    params.get("drive_folder_id").and_then(|v| v.as_str()),
                );
                let telemetry = build_typing_telemetry(&humanized.output, preset, 2026_1223);
                Ok(json!({"humanized": humanized, "typing_telemetry": telemetry}))
            }
            "batch" => {
                let mut normalized = params.clone();
                let Some(arr) = normalized.get_mut("subtasks").and_then(|v| v.as_array_mut()) else {
                    return Err((None, "缺少 subtasks 数组。".to_string()));
                };
                for sub in arr.iter_mut() {
                    Self::normalize_subtask_attachments(sub);
                }
                if let Err(err) = validate_dag(arr) {
                    return Err((Some("INVALID_DAG"), err));
                }
                self.call_blocking("POST", "/api/batch", Some(&normalized), true, timeout)
                    .map_err(|e| (None, e))
            }
            "submit" => {
                let mut normalized = params.clone();
                Self::normalize_subtask_attachments(&mut normalized);
                self.dispatch_waitable_call("/api/subtasks", &normalized, true, timeout)
                    .map_err(|e| (None, e))
            }
            "list" => self
                .call_blocking(
                    "GET",
                    "/api/conversations",
                    None,
                    false,
                    Duration::from_secs(10),
                )
                .map_err(|e| (None, e)),
            "get" => {
                let cid = params.get("conv_id").and_then(|v| v.as_str()).unwrap_or("");
                if cid.is_empty() || matches!(cid, "." | "..") {
                    return Err((None, "conv_id 不能为空。".to_string()));
                }
                let path = format!("/api/conversations/{}", crate::encode_path_segment(cid));
                self.call_blocking("GET", &path, None, false, Duration::from_secs(10))
                    .map_err(|e| (None, e))
            }
            "wait" => self
                .dispatch_waitable_call("/api/wait", params, false, timeout)
                .map_err(|e| (None, e)),
            "send" | "followup" => self
                .dispatch_waitable_call("/api/followup", params, true, timeout)
                .map_err(|e| (None, e)),
            "policy" => self
                .call_blocking(
                    "POST",
                    "/api/policy",
                    Some(params),
                    false,
                    Duration::from_secs(15),
                )
                .map_err(|e| (None, e)),
            "collect" => self
                .call_blocking(
                    "POST",
                    "/api/collect",
                    Some(params),
                    false,
                    Duration::from_secs(30),
                )
                .map_err(|e| (None, e)),
            "delete" => self
                .call_blocking(
                    "POST",
                    "/api/delete",
                    Some(params),
                    false,
                    Duration::from_secs(30),
                )
                .map_err(|e| (None, e)),
            "focus" => {
                let _ = self.call_blocking(
                    "POST",
                    "/api/window",
                    Some(&json!({"visible": true})),
                    true,
                    Duration::from_secs(10),
                );
                self.call_blocking(
                    "POST",
                    "/api/focus",
                    Some(params),
                    true,
                    Duration::from_secs(20),
                )
                .map_err(|e| (None, e))
            }
            "probe" => self
                .call_blocking(
                    "POST",
                    "/api/probe",
                    Some(params),
                    true,
                    Duration::from_secs(25),
                )
                .map_err(|e| (None, e)),
            "drive_list" => self
                .call_blocking(
                    "POST",
                    "/api/drive/list",
                    Some(params),
                    true,
                    Duration::from_secs(30),
                )
                .map_err(|e| (None, e)),
            "drive_collect" => self
                .call_blocking(
                    "POST",
                    "/api/drive/collect",
                    Some(params),
                    true,
                    Duration::from_secs(90),
                )
                .map_err(|e| (None, e)),
            "show" => self
                .call_blocking(
                    "POST",
                    "/api/window",
                    Some(&json!({"visible": true})),
                    true,
                    Duration::from_secs(10),
                )
                .map_err(|e| (None, e)),
            "hide" => self
                .call_blocking(
                    "POST",
                    "/api/window",
                    Some(&json!({"visible": false})),
                    false,
                    Duration::from_secs(10),
                )
                .map_err(|e| (None, e)),
            "shutdown" => self
                .call_blocking(
                    "POST",
                    "/api/shutdown",
                    Some(&json!({})),
                    false,
                    Duration::from_secs(10),
                )
                .map_err(|e| (None, e)),
            other => Err((None, format!("未知 web_worker 操作: {other}"))),
        }
    }

    /// Returns lightweight status summary without forcing daemon startup.
    pub fn status_blocking(&self) -> Value {
        let bin_str = self.binary.as_ref().map(|p| p.display().to_string());
        if let Some(info) = self.live_daemon() {
            match self.call_blocking("GET", "/api/health", None, false, Duration::from_secs(3)) {
                Ok(val) => {
                    return json!({
                        "ok": true,
                        "daemon_running": true,
                        "binary": bin_str,
                        "data_dir": self.data_dir.display().to_string(),
                        "bridge_url": format!("http://{}:{}", info.host, info.port),
                        "health": val.get("data").cloned().unwrap_or(val),
                    });
                }
                Err(err) => {
                    return json!({
                        "ok": false,
                        "daemon_running": false,
                        "binary": bin_str,
                        "data_dir": self.data_dir.display().to_string(),
                        "error": err,
                    });
                }
            }
        }
        json!({
            "ok": true,
            "daemon_running": false,
            "binary": bin_str,
            "data_dir": self.data_dir.display().to_string(),
            "message": "gemini-web-mcp 后台守护尚未启动；派发任务时会自动静默拉起，如需登录请运行 open __login__ 或 gemini-web-mcp gui。",
        })
    }
}

/// Async helper wrapping `net::http_request_json` for Tokio callers.
pub async fn call_bridge_async(
    info: &WorkerDaemonInfo,
    method: &str,
    path: &str,
    body: Option<&Value>,
    timeout: Duration,
) -> io::Result<(u16, Value)> {
    let url = format!("http://{}:{}{}", info.host, info.port, path);
    let headers = [("X-Bridge-Token", info.token.as_str())];
    let (status, text) = net::http_request_json(method, &url, &headers, body, timeout).await?;
    let val = serde_json::from_str::<Value>(&text)
        .unwrap_or_else(|_| json!({"ok": status < 400, "raw": text}));
    Ok((status, val))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn humanizer_preserves_code_and_urls_and_injects_drive_tag() {
        let raw = "```rust\n<task>fn main() {}</task>\n```\n----\n<instructions>请看 `a<b>c` 和 https://example.com/a/b</instructions>";
        let res = humanize_prompt(
            raw,
            HumanizeMode::Natural,
            DriveOutputMode::Force,
            &DriveSettings::default(),
            "arch-01",
            Some("md"),
            None,
        );
        assert!(res.output.contains("<task>fn main() {}</task>"));
        assert!(res.output.contains("`a<b>c`"));
        assert!(res.output.contains("https://example.com/a/b"));
        assert!(!res.output.contains("<instructions>"));
        assert!(res.drive_injected);
        assert_eq!(res.drive_artifact_tag.as_deref(), Some("GWM-arch-01"));
        assert!(res.output.contains("[GWM-arch-01]"));
    }

    #[test]
    fn typing_telemetry_handles_cjk_and_bezier_bounds() {
        let t = build_typing_telemetry(
            "你好世界，hello world! ```\nabc\n```",
            TypingPreset::Natural,
            42,
        );
        assert!(t.ime_chunks >= 1);
        assert!(t.pause_count >= 2);
        assert!(t.estimated_duration_ms > 500);
        assert!(!t.pointer_path.is_empty());
        assert!(t
            .pointer_path
            .iter()
            .all(|(x, y)| (0.0..=1.0).contains(x) && (0.0..=1.0).contains(y)));
    }

    #[test]
    fn dag_validator_orders_and_rejects_cycles() {
        let ok = validate_dag(&[
            json!({"subtask_id": "b", "prompt": "step b", "depends_on": ["a"]}),
            json!({"subtask_id": "a", "prompt": "step a"}),
        ])
        .unwrap();
        assert_eq!(ok, vec!["a".to_string(), "b".to_string()]);

        let cyc = validate_dag(&[
            json!({"subtask_id": "a", "prompt": "x", "depends_on": ["b"]}),
            json!({"subtask_id": "b", "prompt": "y", "depends_on": ["a"]}),
        ]);
        assert!(cyc.is_err());

        let missing =
            validate_dag(&[json!({"subtask_id": "a", "prompt": "x", "depends_on": ["ghost"]})]);
        assert!(missing.is_err());
    }

    #[test]
    fn call_blocking_rejects_http_4xx_and_5xx_and_crlf() {
        use std::io::Read as _;
        use std::net::TcpListener;

        let dir = env::temp_dir().join(format!("qqbot_ww_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            if let Ok((mut s, _)) = listener.accept() {
                let mut buf = [0u8; 512];
                let _ = s.read(&mut buf);
                let _ = s.write_all(
                    b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 17\r\n\r\n{\"detail\":\"boom\"}",
                );
            }
        });
        fs::write(
            dir.join("daemon.json"),
            json!({
                "pid": std::process::id(),
                "host": "127.0.0.1",
                "port": port,
                "token": "tok-1"
            })
            .to_string(),
        )
        .unwrap();

        let client = WebWorkerClient {
            binary: None,
            data_dir: dir.clone(),
        };
        let crlf_err = client
            .call_blocking(
                "GET",
                "/api/health\r\nX-Bad: 1",
                None,
                false,
                Duration::from_secs(1),
            )
            .unwrap_err();
        assert!(crlf_err.contains("CR/LF"));

        let http_err = client
            .call_blocking("GET", "/api/health", None, false, Duration::from_secs(2))
            .unwrap_err();
        assert!(http_err.contains("500") && http_err.contains("boom"));
        let _ = handle.join();
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn normalize_subtask_attachments_converts_legacy_strings_to_attachment_specs() {
        let mut body = json!({
            "prompt": "分析图片与文档",
            "attachments": ["notes.md", {"kind": "file", "path": "extra.py"}],
            "images": ["ref.png"],
            "drive_files": ["https://docs.google.com/document/d/abc/edit"]
        });
        WebWorkerClient::normalize_subtask_attachments(&mut body);
        assert!(body.get("images").is_none());
        assert!(body.get("drive_files").is_none());
        assert_eq!(
            body["attachments"],
            json!([
                {"kind": "file", "path": "notes.md"},
                {"kind": "file", "path": "extra.py"},
                {"kind": "image", "path": "ref.png"},
                {"kind": "drive", "drive_url": "https://docs.google.com/document/d/abc/edit"}
            ])
        );
    }

    #[test]
    fn dispatch_action_submit_polls_wait_when_capped() {
        use std::io::Read;
        use std::net::{Shutdown, TcpListener};

        fn read_full_http_request(stream: &mut TcpStream) -> String {
            let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
            let mut raw = Vec::new();
            let mut buf = [0u8; 4096];
            let mut expected_total: Option<usize> = None;
            loop {
                match stream.read(&mut buf) {
                    Ok(0) => break,
                    Ok(n) => {
                        raw.extend_from_slice(&buf[..n]);
                        if expected_total.is_none() {
                            if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
                                let header_end = pos + 4;
                                let headers = String::from_utf8_lossy(&raw[..header_end]);
                                let content_len = headers
                                    .lines()
                                    .find_map(|line| {
                                        let (k, v) = line.split_once(':')?;
                                        if k.trim().eq_ignore_ascii_case("content-length") {
                                            v.trim().parse::<usize>().ok()
                                        } else {
                                            None
                                        }
                                    })
                                    .unwrap_or(0);
                                expected_total = Some(header_end + content_len);
                            }
                        }
                        if let Some(total) = expected_total {
                            if raw.len() >= total {
                                break;
                            }
                        }
                    }
                    Err(_) => break,
                }
            }
            String::from_utf8_lossy(&raw).into_owned()
        }

        let dir = env::temp_dir().join(format!("qqbot_ww_poll_{}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = thread::spawn(move || {
            for idx in 0..2 {
                if let Ok((mut s, _)) = listener.accept() {
                    let req = read_full_http_request(&mut s);
                    let body = if idx == 0 {
                        assert!(req.starts_with("POST /api/subtasks "), "req0={req}");
                        assert!(req.contains("\"kind\":\"image\""), "req0={req}");
                        assert!(!req.contains("\"images\""), "req0={req}");
                        json!({
                            "ok": true,
                            "completed": false,
                            "wait_capped": true,
                            "next_action": "poll_wait",
                            "data": {
                                "conv_id": "conv_poll_rust",
                                "state": "running"
                            }
                        })
                        .to_string()
                    } else {
                        assert!(req.starts_with("POST /api/wait "), "req1={req}");
                        json!({
                            "ok": true,
                            "completed": true,
                            "wait_capped": false,
                            "next_action": "done",
                            "data": {
                                "conv_id": "conv_poll_rust",
                                "state": "completed",
                                "latest_response": "轮询完成"
                            }
                        })
                        .to_string()
                    };
                    let resp = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = s.write_all(resp.as_bytes());
                    let _ = s.flush();
                    let _ = s.shutdown(Shutdown::Write);
                }
            }
        });
        fs::write(
            dir.join("daemon.json"),
            json!({
                "pid": std::process::id(),
                "host": "127.0.0.1",
                "port": port,
                "token": "tok-poll"
            })
            .to_string(),
        )
        .unwrap();

        let client = WebWorkerClient {
            binary: None,
            data_dir: dir.clone(),
        };
        let out = client
            .dispatch_action(
                "submit",
                &json!({"prompt": "test", "images": ["ref.png"], "wait": true, "wait_timeout_secs": 120}),
                Duration::from_secs(120),
            )
            .unwrap();
        let _ = handle.join();
        let _ = fs::remove_dir_all(&dir);
        assert_eq!(out["data"]["latest_response"], "轮询完成");
    }
}
