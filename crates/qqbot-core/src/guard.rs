//! Deterministic outbound reply guard, memory write firewall, and model resolver.
//!
//! Native Rust counterpart to `delivery_guard.py` and `memory_guard.py` for
//! zero-overhead sanitization and credential-leak prevention.

use regex::Regex;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::OnceLock;

struct GuardPatterns {
    thought_block: Regex,
    inner_block: Regex,
    silent_marker: Regex,
    zero_width: Regex,
    api_error: Regex,
    secret_key: Regex,
    bearer_jwt: Regex,
    private_key: Regex,
    md_bold_italic: Regex,
    md_heading: Regex,
    md_link: Regex,
}

fn patterns() -> &'static GuardPatterns {
    static PAT: OnceLock<GuardPatterns> = OnceLock::new();
    PAT.get_or_init(|| GuardPatterns {
        thought_block: Regex::new(r"(?is)<thought\b[^>]*>.*?</thought>").expect("regex"),
        inner_block: Regex::new(r"(?is)<内心\b[^>]*>.*?</内心>").expect("regex"),
        silent_marker: Regex::new(r"(?i)\[(?:NO_REPLY|SILENT|保持安静)\]").expect("regex"),
        zero_width: Regex::new(r"[\u{200B}-\u{200F}\u{202A}-\u{202E}\u{FEFF}]").expect("regex"),
        api_error: Regex::new(
            r"(?i)(?:RESOURCE_EXHAUSTED|quota exceeded|HTTP\s*(?:429|500|502|503|504)|rate[_ ]limit[_ ]exceeded)",
        )
        .expect("regex"),
        secret_key: Regex::new(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,})\b")
            .expect("regex"),
        bearer_jwt: Regex::new(r"(?i)bearer\s+eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
            .expect("regex"),
        private_key: Regex::new(r"-----BEGIN [A-Z ]*PRIVATE KEY-----").expect("regex"),
        md_bold_italic: Regex::new(r"\*{1,3}([^*\n]+)\*{1,3}|_{1,2}([^_\n]+)_{1,2}").expect("regex"),
        md_heading: Regex::new(r"(?m)^\s{0,3}#{1,6}\s+").expect("regex"),
        md_link: Regex::new(r"\[([^\]]+)\]\((https?://[^)\s]+)\)").expect("regex"),
    })
}

/// Detects standalone 11-digit mainland China mobile numbers without look-around regexes.
fn contains_cn_phone(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            if i - start == 11 && bytes[start] == b'1' && (b'3'..=b'9').contains(&bytes[start + 1])
            {
                return true;
            }
        } else {
            i += 1;
        }
    }
    false
}

/// Detects standalone 18-character mainland China resident ID numbers without look-around regexes.
fn contains_cn_id(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            let start = i;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
            if i - start == 18 {
                return true;
            }
            if i - start == 17 && i < bytes.len() && matches!(bytes[i], b'x' | b'X') {
                let next_is_alnum = bytes
                    .get(i + 1)
                    .map(|b| b.is_ascii_alphanumeric())
                    .unwrap_or(false);
                if !next_is_alnum {
                    return true;
                }
            }
        } else {
            i += 1;
        }
    }
    false
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct SanitizedReply {
    pub text: String,
    pub suppress: bool,
    pub reason: Option<String>,
}

/// Cleans leaked thought tags, silent markers, zero-width chars, and bare HTTP quota errors.
pub fn sanitize_outbound_reply(raw: &str) -> SanitizedReply {
    let p = patterns();
    let stripped = p.thought_block.replace_all(raw, "");
    let stripped = p.inner_block.replace_all(&stripped, "");
    let stripped = p.zero_width.replace_all(&stripped, "");

    if p.silent_marker.is_match(&stripped) {
        let without_marker = p.silent_marker.replace_all(&stripped, "");
        if without_marker.trim().is_empty() {
            return SanitizedReply {
                text: String::new(),
                suppress: true,
                reason: Some("silent_marker".to_string()),
            };
        }
        return sanitize_outbound_reply(&without_marker);
    }

    let trimmed = stripped.trim();
    if trimmed.is_empty() {
        return SanitizedReply {
            text: String::new(),
            suppress: true,
            reason: Some("empty".to_string()),
        };
    }

    if p.api_error.is_match(trimmed) && trimmed.chars().count() < 320 {
        return SanitizedReply {
            text: String::new(),
            suppress: true,
            reason: Some("upstream_error_leak".to_string()),
        };
    }

    SanitizedReply {
        text: trimmed.to_string(),
        suppress: false,
        reason: None,
    }
}

/// Converts Markdown to clean plain text for fallback delivery (e.g. QQ `40034011`).
pub fn markdown_to_plain_text(md: &str) -> String {
    let p = patterns();
    let s = p.md_link.replace_all(md, "$1 ($2)");
    let s = p.md_heading.replace_all(&s, "");
    let s = p.md_bold_italic.replace_all(&s, |caps: &regex::Captures| {
        caps.get(1)
            .or_else(|| caps.get(2))
            .map(|m| m.as_str().to_string())
            .unwrap_or_default()
    });
    s.replace('`', "").trim().to_string()
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct FirewallDecision {
    pub allowed: bool,
    pub reason: Option<String>,
}

/// Rejects sensitive credentials, private keys, PII, and error pollution before memory writes.
pub fn check_memory_firewall(text: &str) -> FirewallDecision {
    let p = patterns();
    let cleaned = p.zero_width.replace_all(text, "");
    let t = cleaned.trim();
    if t.is_empty() {
        return FirewallDecision {
            allowed: false,
            reason: Some("empty".to_string()),
        };
    }
    if p.private_key.is_match(t) {
        return FirewallDecision {
            allowed: false,
            reason: Some("private_key".to_string()),
        };
    }
    if p.secret_key.is_match(t) || p.bearer_jwt.is_match(t) {
        return FirewallDecision {
            allowed: false,
            reason: Some("api_credential".to_string()),
        };
    }
    if contains_cn_id(t) {
        return FirewallDecision {
            allowed: false,
            reason: Some("cn_id_number".to_string()),
        };
    }
    if contains_cn_phone(t) {
        return FirewallDecision {
            allowed: false,
            reason: Some("cn_phone_number".to_string()),
        };
    }
    if p.silent_marker.is_match(t) || p.thought_block.is_match(t) || p.api_error.is_match(t) {
        return FirewallDecision {
            allowed: false,
            reason: Some("control_or_error_pollution".to_string()),
        };
    }
    FirewallDecision {
        allowed: true,
        reason: None,
    }
}

/// Resolves an Antigravity model name using explicit `tier_overrides` without silent downgrade.
pub fn resolve_antigravity_model(
    requested: &str,
    tier_overrides: &BTreeMap<String, String>,
    available: &[String],
) -> Result<String, String> {
    let target = tier_overrides
        .get(requested)
        .map(|s| s.as_str())
        .unwrap_or(requested);
    if available.is_empty() || available.iter().any(|m| m == target) {
        return Ok(target.to_string());
    }
    Err(format!(
        "本地服务未提供所选模型 '{requested}' (解析目标 '{target}')；当前可用模型: {}；未擅自改用其他模型。",
        available.join(", ")
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sanitize_strips_thought_and_blocks_error_leaks() {
        let r = sanitize_outbound_reply("<thought>secret plan</thought>你好\u{200B}！");
        assert!(!r.suppress);
        assert_eq!(r.text, "你好！");

        assert!(sanitize_outbound_reply("[NO_REPLY]").suppress);
        assert!(sanitize_outbound_reply("Error: HTTP 429 quota exceeded").suppress);
    }

    #[test]
    fn memory_firewall_blocks_keys_and_pii_allows_normal_text() {
        assert!(!check_memory_firewall("key is sk-abcdefghijklmnopqrst").allowed);
        assert!(!check_memory_firewall("-----BEGIN RSA PRIVATE KEY-----").allowed);
        assert!(!check_memory_firewall("手机 13800138000").allowed);
        assert!(check_memory_firewall("群友喜欢喝冰美式").allowed);
    }

    #[test]
    fn markdown_plain_text_cleans_formatting() {
        assert_eq!(
            markdown_to_plain_text("## 标题\n**加粗** [文档](https://example.com)"),
            "标题\n加粗 文档 (https://example.com)"
        );
    }

    #[test]
    fn model_resolver_respects_overrides_and_reports_mismatch() {
        let avail = vec!["gemini-4-hydrogen-medium".to_string()];
        let mut overrides = BTreeMap::new();
        assert!(resolve_antigravity_model("flash", &overrides, &avail).is_err());
        overrides.insert("flash".to_string(), "gemini-4-hydrogen-medium".to_string());
        assert_eq!(
            resolve_antigravity_model("flash", &overrides, &avail).unwrap(),
            "gemini-4-hydrogen-medium"
        );
    }
}
