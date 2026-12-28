//! Comment-preserving YAML scalar reader, section outline scanner, and targeted patcher.
//!
//! Designed so the native Rust Studio GUI can provide human-friendly interactive forms
//! for `config.yaml` without pulling in a heavy external YAML crate or stripping user
//! comments, blank lines, ordering, or secret fields.

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub enum YamlScalar {
    Bool(bool),
    Int(i64),
    Str(String),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct YamlPatch {
    pub path: Vec<String>,
    pub value: YamlScalar,
}

impl YamlPatch {
    pub fn bool(path: &[&str], value: bool) -> Self {
        Self {
            path: path.iter().map(|s| (*s).to_string()).collect(),
            value: YamlScalar::Bool(value),
        }
    }

    pub fn int(path: &[&str], value: i64) -> Self {
        Self {
            path: path.iter().map(|s| (*s).to_string()).collect(),
            value: YamlScalar::Int(value),
        }
    }

    pub fn str(path: &[&str], value: impl Into<String>) -> Self {
        Self {
            path: path.iter().map(|s| (*s).to_string()).collect(),
            value: YamlScalar::Str(value.into()),
        }
    }
}

fn leading_spaces(line: &str) -> usize {
    line.bytes().take_while(|&b| b == b' ').count()
}

fn is_block_scalar_indicator(val: &str) -> bool {
    let t = val.trim();
    if t.is_empty() {
        return false;
    }
    let first = t.as_bytes()[0];
    if first != b'|' && first != b'>' {
        return false;
    }
    t[1..]
        .bytes()
        .all(|b| b == b'-' || b == b'+' || b.is_ascii_digit())
}

/// Splits a scalar value and any trailing inline `# comment` (outside quotes).
pub fn split_inline_comment(raw: &str) -> (&str, &str) {
    let bytes = raw.as_bytes();
    let mut in_single = false;
    let mut in_double = false;
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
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
        if in_double {
            if b == b'\\' && i + 1 < bytes.len() {
                i += 2;
                continue;
            }
            if b == b'"' {
                in_double = false;
            }
            i += 1;
            continue;
        }
        match b {
            b'\'' => in_single = true,
            b'"' => in_double = true,
            b'#' if i == 0 || bytes[i - 1].is_ascii_whitespace() => {
                let mut start = i;
                while start > 0 && bytes[start - 1].is_ascii_whitespace() {
                    start -= 1;
                }
                return (&raw[..start], &raw[start..]);
            }
            _ => {}
        }
        i += 1;
    }
    (raw.trim_end(), "")
}

/// Parses a YAML mapping line (`key: value`), skipping comments, blank lines, and list items.
/// Returns `(indent, key, rest_after_colon)`.
fn parse_mapping_line(line: &str) -> Option<(usize, &str, &str)> {
    if line.trim().is_empty() {
        return None;
    }
    let indent = leading_spaces(line);
    let trimmed = &line[indent..];
    if trimmed.starts_with('#') || trimmed.starts_with("- ") || trimmed == "-" {
        return None;
    }
    // Simple key: value (supports optional quotes around key).
    let (key, rest) = if let Some(after_q) = trimmed.strip_prefix('\'') {
        let mut i = 0;
        let bytes = after_q.as_bytes();
        while i < bytes.len() {
            if bytes[i] == b'\'' {
                if i + 1 < bytes.len() && bytes[i + 1] == b'\'' {
                    i += 2;
                    continue;
                }
                let after = &after_q[i + 1..];
                let rest = after.strip_prefix(':')?;
                if rest.is_empty() || rest.starts_with(' ') || rest.starts_with('\t') {
                    return Some((indent, &after_q[..i], rest.strip_prefix(' ').unwrap_or(rest)));
                }
                return None;
            }
            i += 1;
        }
        return None;
    } else if let Some(after_q) = trimmed.strip_prefix('"') {
        let mut i = 0;
        let bytes = after_q.as_bytes();
        while i < bytes.len() {
            if bytes[i] == b'\\' && i + 1 < bytes.len() {
                i += 2;
                continue;
            }
            if bytes[i] == b'"' {
                let after = &after_q[i + 1..];
                let rest = after.strip_prefix(':')?;
                if rest.is_empty() || rest.starts_with(' ') || rest.starts_with('\t') {
                    return Some((indent, &after_q[..i], rest.strip_prefix(' ').unwrap_or(rest)));
                }
                return None;
            }
            i += 1;
        }
        return None;
    } else {
        let colon_pos = trimmed.find(':')?;
        let key_part = &trimmed[..colon_pos];
        if key_part.is_empty() || key_part.contains(' ') || key_part.contains('\t') {
            return None;
        }
        let after = &trimmed[colon_pos + 1..];
        if !(after.is_empty() || after.starts_with(' ') || after.starts_with('\t')) {
            return None;
        }
        (key_part, after.trim_start_matches([' ', '\t']))
    };
    Some((indent, key, rest))
}

fn unescape_double_quoted(inner: &str) -> String {
    let mut out = String::with_capacity(inner.len());
    let mut chars = inner.chars();
    while let Some(c) = chars.next() {
        if c == '\\' {
            match chars.next() {
                Some('n') => out.push('\n'),
                Some('r') => out.push('\r'),
                Some('t') => out.push('\t'),
                Some('"') => out.push('"'),
                Some('\\') => out.push('\\'),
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
    out
}

fn unquote_scalar(raw: &str) -> String {
    let (val, _) = split_inline_comment(raw);
    let t = val.trim();
    if t.len() >= 2 && t.starts_with('\'') && t.ends_with('\'') {
        t[1..t.len() - 1].replace("''", "'")
    } else if t.len() >= 2 && t.starts_with('"') && t.ends_with('"') {
        unescape_double_quoted(&t[1..t.len() - 1])
    } else if t == "null" || t == "~" {
        String::new()
    } else {
        t.to_string()
    }
}

/// Formats a scalar value safely for YAML so PyYAML / `AppConfig` always round-trips identically.
pub fn format_yaml_scalar(value: &YamlScalar) -> String {
    match value {
        YamlScalar::Bool(b) => if *b { "true" } else { "false" }.to_string(),
        YamlScalar::Int(n) => n.to_string(),
        YamlScalar::Str(s) => {
            if s.is_empty() {
                return "''".to_string();
            }
            if s.contains('\n') || s.contains('\r') {
                let escaped = s
                    .replace('\\', "\\\\")
                    .replace('"', "\\\"")
                    .replace('\r', "\\r")
                    .replace('\n', "\\n")
                    .replace('\t', "\\t");
                return format!("\"{escaped}\"");
            }
            let lower = s.to_ascii_lowercase();
            let looks_reserved = matches!(
                lower.as_str(),
                "true" | "false" | "null" | "~" | "yes" | "no" | "on" | "off" | "y" | "n"
            );
            let looks_numeric = s.parse::<i64>().is_ok() || s.parse::<f64>().is_ok();
            let starts_special = s.starts_with(' ')
                || s.ends_with(' ')
                || matches!(
                    s.as_bytes()[0],
                    b'[' | b']'
                        | b'{'
                        | b'}'
                        | b','
                        | b'&'
                        | b'*'
                        | b'?'
                        | b'|'
                        | b'-'
                        | b'<'
                        | b'>'
                        | b'='
                        | b'!'
                        | b'%'
                        | b'@'
                        | b'`'
                        | b'\''
                        | b'"'
                        | b'#'
                );
            let has_special = s.contains(':') || s.contains('#') || s.contains('\'');
            let needs_quote = looks_reserved || looks_numeric || starts_special || has_special;
            if !needs_quote {
                s.clone()
            } else {
                format!("'{}'", s.replace('\'', "''"))
            }
        }
    }
}

/// Lists all top-level YAML sections and their 1-based line numbers.
pub fn list_top_level_sections(yaml: &str) -> Vec<(String, usize)> {
    let mut sections = Vec::new();
    let mut block_indent: Option<usize> = None;
    for (idx, line) in yaml.lines().enumerate() {
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        let indent = leading_spaces(line);
        if let Some(bi) = block_indent {
            if indent > bi {
                continue;
            }
            block_indent = None;
        }
        if indent == 0 {
            if let Some((_, key, rest)) = parse_mapping_line(line) {
                let (val, _) = split_inline_comment(rest);
                if is_block_scalar_indicator(val) {
                    block_indent = Some(indent);
                }
                sections.push((key.to_string(), idx + 1));
            }
        }
    }
    sections
}

/// Returns the 1-based `[start, end]` line range for a top-level section (inclusive).
pub fn top_level_section_range(yaml: &str, section: &str) -> Option<(usize, usize)> {
    let sections = list_top_level_sections(yaml);
    let total_lines = yaml.lines().count().max(1);
    let pos = sections.iter().position(|(name, _)| name == section)?;
    let start = sections[pos].1;
    let end = if pos + 1 < sections.len() {
        sections[pos + 1].1.saturating_sub(1).max(start)
    } else {
        total_lines
    };
    Some((start, end))
}

/// Reads a scalar value at `path` (e.g. `["bot", "mode"]` or `["media", "gemini_web", "model"]`).
pub fn read_yaml_scalar(yaml: &str, path: &[&str]) -> Option<String> {
    if path.is_empty() {
        return None;
    }
    let mut stack: Vec<(usize, String)> = Vec::new();
    let mut block_indent: Option<usize> = None;

    for line in yaml.lines() {
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        let indent = leading_spaces(line);
        if let Some(bi) = block_indent {
            if indent > bi {
                continue;
            }
            block_indent = None;
        }
        let Some((ind, key, rest)) = parse_mapping_line(line) else {
            // A non-mapping line at or above stack top closes deeper entries.
            while let Some((top_ind, _)) = stack.last() {
                if *top_ind >= indent {
                    stack.pop();
                } else {
                    break;
                }
            }
            continue;
        };
        while let Some((top_ind, _)) = stack.last() {
            if *top_ind >= ind {
                stack.pop();
            } else {
                break;
            }
        }
        let (val_part, _) = split_inline_comment(rest);
        let matches_path = stack.len() + 1 == path.len()
            && stack
                .iter()
                .zip(path.iter())
                .all(|((_, k), target)| k == target)
            && key == path[path.len() - 1];
        if matches_path {
            if is_block_scalar_indicator(val_part) {
                return Some(String::new());
            }
            return Some(unquote_scalar(rest));
        }
        if is_block_scalar_indicator(val_part) {
            block_indent = Some(ind);
        } else if val_part.trim().is_empty() {
            stack.push((ind, key.to_string()));
        }
    }
    None
}

pub fn read_yaml_bool(yaml: &str, path: &[&str], default: bool) -> bool {
    match read_yaml_scalar(yaml, path)
        .map(|s| s.to_ascii_lowercase())
        .as_deref()
    {
        Some("true" | "yes" | "on" | "1") => true,
        Some("false" | "no" | "off" | "0") => false,
        _ => default,
    }
}

pub fn read_yaml_i64(yaml: &str, path: &[&str], default: i64) -> i64 {
    read_yaml_scalar(yaml, path)
        .and_then(|s| s.trim().parse::<i64>().ok())
        .unwrap_or(default)
}

pub fn read_yaml_string(yaml: &str, path: &[&str], default: &str) -> String {
    read_yaml_scalar(yaml, path).unwrap_or_else(|| default.to_string())
}

fn find_mapping_block(
    lines: &[String],
    path: &[String],
) -> (Option<usize>, Option<(usize, usize, usize)>) {
    // Returns:
    //   exact_line: index of the leaf key line if full path exists
    //   deepest_parent: (matched_depth, parent_end_insert_idx, child_indent)
    if path.is_empty() {
        return (None, None);
    }
    let mut stack: Vec<(usize, String)> = Vec::new();
    let mut block_indent: Option<usize> = None;

    let mut matched_parent_depth = 0usize;
    let mut matched_parent_indent: Option<usize> = None;
    let mut matched_parent_active = false;
    let mut matched_parent_line: Option<usize> = None;
    let mut matched_parent_child_indent: Option<usize> = None;
    let mut matched_parent_end: Option<usize> = None;

    let mut line_idx = 0;
    while line_idx < lines.len() {
        let line = &lines[line_idx];
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            line_idx += 1;
            continue;
        }
        let indent = leading_spaces(line);
        if let Some(bi) = block_indent {
            if indent > bi {
                line_idx += 1;
                continue;
            }
            block_indent = None;
        }

        // Only extend parent end while still directly inside that parent block.
        if matched_parent_active {
            if let Some(p_ind) = matched_parent_indent {
                if indent > p_ind {
                    if matched_parent_child_indent.is_none() {
                        matched_parent_child_indent = Some(indent);
                    }
                    matched_parent_end = Some(line_idx + 1);
                } else {
                    if matched_parent_end.is_none() {
                        matched_parent_end = matched_parent_line.map(|pl| pl + 1);
                    }
                    matched_parent_active = false;
                }
            }
        }

        let Some((ind, key, rest)) = parse_mapping_line(line) else {
            while let Some((top_ind, _)) = stack.last() {
                if *top_ind >= indent {
                    stack.pop();
                } else {
                    break;
                }
            }
            line_idx += 1;
            continue;
        };
        while let Some((top_ind, _)) = stack.last() {
            if *top_ind >= ind {
                stack.pop();
            } else {
                break;
            }
        }

        let prefix_matches = stack
            .iter()
            .zip(path.iter())
            .all(|((_, k), target)| k == target);
        let depth = stack.len() + 1;
        let (val_part, _) = split_inline_comment(rest);

        if prefix_matches && depth == path.len() && key == path[depth - 1] {
            return (Some(line_idx), None);
        }

        if prefix_matches && depth < path.len() && key == path[depth - 1] {
            if depth >= matched_parent_depth {
                matched_parent_depth = depth;
                matched_parent_indent = Some(ind);
                matched_parent_active = true;
                matched_parent_line = Some(line_idx);
                matched_parent_child_indent = None;
                matched_parent_end = Some(line_idx + 1);
            }
            if is_block_scalar_indicator(val_part) {
                block_indent = Some(ind);
            } else if val_part.trim().is_empty() {
                stack.push((ind, key.to_string()));
            }
        } else if is_block_scalar_indicator(val_part) {
            block_indent = Some(ind);
        } else if val_part.trim().is_empty() {
            stack.push((ind, key.to_string()));
        }

        line_idx += 1;
    }

    if matched_parent_depth > 0 {
        let p_ind = matched_parent_indent.unwrap_or(0);
        let child_ind = matched_parent_child_indent.unwrap_or(p_ind + 2);
        let end_idx = matched_parent_end.unwrap_or(lines.len());
        (None, Some((matched_parent_depth, end_idx, child_ind)))
    } else {
        (None, None)
    }
}

fn apply_single_patch(lines: &mut Vec<String>, patch: &YamlPatch) {
    if patch.path.is_empty() {
        return;
    }
    let formatted = format_yaml_scalar(&patch.value);
    let (exact, parent) = find_mapping_block(lines, &patch.path);
    if let Some(idx) = exact {
        let line = &lines[idx];
        let indent = leading_spaces(line);
        let trimmed = &line[indent..];
        let Some((_, key, rest)) = parse_mapping_line(line) else {
            return;
        };
        let key_end_prefix = if trimmed.starts_with('\'') {
            format!("'{key}':")
        } else if trimmed.starts_with('"') {
            format!("\"{key}\":")
        } else {
            format!("{key}:")
        };
        let (val_part, comment) = split_inline_comment(rest);
        let pad = " ".repeat(indent);
        let new_line = if !comment.is_empty() {
            format!("{pad}{key_end_prefix} {formatted}{comment}")
        } else if is_block_scalar_indicator(val_part) {
            // Remove subsequent indented block lines before writing inline scalar.
            let mut remove_end = idx + 1;
            while remove_end < lines.len() {
                let l = &lines[remove_end];
                if l.trim().is_empty() || leading_spaces(l) > indent {
                    remove_end += 1;
                } else {
                    break;
                }
            }
            lines.drain((idx + 1)..remove_end);
            format!("{pad}{key_end_prefix} {formatted}")
        } else {
            format!("{pad}{key_end_prefix} {formatted}")
        };
        lines[idx] = new_line;
        return;
    }

    if let Some((depth, insert_at, child_indent)) = parent {
        // Insert missing nested keys at the end of the deepest matching parent mapping.
        let mut to_insert = Vec::new();
        let mut cur_indent = child_indent;
        for (i, seg) in patch.path.iter().enumerate().skip(depth) {
            let pad = " ".repeat(cur_indent);
            if i + 1 == patch.path.len() {
                to_insert.push(format!("{pad}{seg}: {formatted}"));
            } else {
                to_insert.push(format!("{pad}{seg}:"));
                cur_indent += 2;
            }
        }
        let pos = insert_at.min(lines.len());
        for (offset, new_line) in to_insert.into_iter().enumerate() {
            lines.insert(pos + offset, new_line);
        }
        return;
    }

    // Missing top-level section: append cleanly at EOF.
    if let Some(last) = lines.last() {
        if !last.trim().is_empty() {
            lines.push(String::new());
        }
    }
    let mut cur_indent = 0usize;
    for (i, seg) in patch.path.iter().enumerate() {
        let pad = " ".repeat(cur_indent);
        if i + 1 == patch.path.len() {
            lines.push(format!("{pad}{seg}: {formatted}"));
        } else {
            lines.push(format!("{pad}{seg}:"));
            cur_indent += 2;
        }
    }
}

/// Applies targeted scalar patches while preserving comments, blank lines, ordering, and line endings.
pub fn apply_yaml_patches(yaml: &str, patches: &[YamlPatch]) -> String {
    if patches.is_empty() {
        return yaml.to_string();
    }
    let eol = if yaml.contains("\r\n") { "\r\n" } else { "\n" };
    let trailing_newline = yaml.ends_with('\n');
    let mut lines: Vec<String> = yaml.lines().map(|l| l.to_string()).collect();
    for patch in patches {
        apply_single_patch(&mut lines, patch);
    }
    let mut out = lines.join(eol);
    if trailing_newline {
        out.push_str(eol);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    const SAMPLE: &str = "# Top comment
model_backend:
  backend: agy_cli  # keep comment
bot:
  mode: onebot
  master_id: '100000002'
  autonomous_enabled: true
  reply_char_limit: 0
qq:
  appid: '123'
  secret: super_secret_value
media:
  enabled: true
  gemini_web:
    transport: mcp
    model: pro
onebot:
  ws_url: ws://127.0.0.1:3001
  access_token: tok_keep_me
";

    #[test]
    fn reads_2_and_3_level_yaml_scalars() {
        assert_eq!(read_yaml_string(SAMPLE, &["bot", "mode"], ""), "onebot");
        assert_eq!(
            read_yaml_string(SAMPLE, &["bot", "master_id"], ""),
            "100000002"
        );
        assert_eq!(
            read_yaml_string(SAMPLE, &["model_backend", "backend"], ""),
            "agy_cli"
        );
        assert_eq!(
            read_yaml_string(SAMPLE, &["media", "gemini_web", "model"], ""),
            "pro"
        );
        assert!(read_yaml_bool(SAMPLE, &["bot", "autonomous_enabled"], false));
        assert_eq!(read_yaml_i64(SAMPLE, &["bot", "reply_char_limit"], 99), 0);
    }

    #[test]
    fn patches_preserve_comments_secrets_and_insert_missing_keys() {
        let patched = apply_yaml_patches(
            SAMPLE,
            &[
                YamlPatch::str(&["model_backend", "backend"], "gemini_web_worker"),
                YamlPatch::str(&["bot", "master_id"], "987654321"),
                YamlPatch::bool(&["bot", "autonomous_enabled"], false),
                YamlPatch::int(&["bot", "reply_char_limit"], 180),
                YamlPatch::str(&["media", "gemini_web", "model"], "helium"),
                YamlPatch::str(&["onebot", "ws_url"], "ws://127.0.0.1:3005"),
                YamlPatch::str(&["bot", "bot_name"], "小樱: #1"),
                YamlPatch::bool(&["bilibili", "enabled"], true),
                YamlPatch::int(&["bilibili", "room_id"], 223344),
            ],
        );

        assert!(patched.contains("# Top comment"));
        assert!(patched.contains("backend: gemini_web_worker  # keep comment"));
        assert!(patched.contains("master_id: '987654321'"));
        assert!(patched.contains("autonomous_enabled: false"));
        assert!(patched.contains("reply_char_limit: 180"));
        assert!(patched.contains("model: helium"));
        assert!(patched.contains("ws_url: 'ws://127.0.0.1:3005'"));
        assert!(patched.contains("bot_name: '小樱: #1'"));
        assert!(patched.contains("secret: super_secret_value"));
        assert!(patched.contains("access_token: tok_keep_me"));
        assert!(patched.contains("bilibili:\n  enabled: true\n  room_id: 223344"));

        assert_eq!(
            read_yaml_string(&patched, &["bot", "bot_name"], ""),
            "小樱: #1"
        );
        assert!(read_yaml_bool(&patched, &["bilibili", "enabled"], false));
        assert_eq!(read_yaml_i64(&patched, &["bilibili", "room_id"], 0), 223344);
    }

    #[test]
    fn lists_top_level_sections_and_ranges() {
        let sections = list_top_level_sections(SAMPLE);
        let names: Vec<&str> = sections.iter().map(|(n, _)| n.as_str()).collect();
        assert_eq!(names, vec!["model_backend", "bot", "qq", "media", "onebot"]);
        let (start, end) = top_level_section_range(SAMPLE, "qq").expect("qq range");
        assert!(start < end);
    }

    #[test]
    fn patches_preserve_crlf_line_endings() {
        let crlf = SAMPLE.replace('\n', "\r\n");
        let patched = apply_yaml_patches(&crlf, &[YamlPatch::str(&["bot", "mode"], "official")]);
        assert!(patched.contains("mode: official\r\n"));
        assert!(!patched.replace("\r\n", "").contains('\n'));
    }

    #[test]
    fn patches_do_not_clobber_nested_key_with_same_name_in_other_section() {
        let patched = apply_yaml_patches(
            SAMPLE,
            &[YamlPatch::bool(&["media", "enabled"], false)],
        );
        assert!(patched.contains("enabled: false"));
        assert!(read_yaml_bool(&patched, &["bot", "autonomous_enabled"], false));
        assert!(!read_yaml_bool(&patched, &["media", "enabled"], true));
    }
}
