//! Native Rust `personas.yaml` reader & atomic active-persona switcher.
//!
//! Avoids pulling a heavy YAML parser into the offline-locked workspace while
//! handling standard PyYAML-dumped and hand-edited `personas.yaml` safely
//! (arbitrary indentation, multi-line single/double-quoted & block scalars,
//! inline comments, YAML-safe quoting on write, and atomic `.bak` rollback).

use crate::config::read_text_utf8_strip_bom;
use serde::{Deserialize, Serialize};
use std::fs;
use std::io::Write;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PersonaSummary {
    pub name: String,
    pub id: String,
    pub description: String,
    pub greeting: String,
    pub prompt_preview: String,
    pub prompt_chars: usize,
    pub active: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct PersonaDetail {
    pub name: String,
    pub id: String,
    pub description: String,
    pub greeting: String,
    pub prompt: String,
    pub tags: Vec<String>,
    pub active: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct PersonasDetailedSnapshot {
    pub active: String,
    pub presets: Vec<PersonaDetail>,
}

#[derive(Debug, Clone)]
pub struct PersonaEdit {
    pub name: String,
    pub description: String,
    pub greeting: String,
    pub prompt: String,
    pub tags: Vec<String>,
    pub set_active: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PersonasSnapshot {
    pub active: String,
    pub presets: Vec<PersonaSummary>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PromptCollectMode {
    None,
    Block,
    SingleQuoted,
    DoubleQuoted,
}

fn strip_inline_comment(raw: &str) -> &str {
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
            b'#' if i == 0 || bytes[i - 1].is_ascii_whitespace() => return raw[..i].trim_end(),
            _ => {}
        }
        i += 1;
    }
    raw.trim_end()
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

fn unquote_yaml_scalar(raw: &str) -> String {
    let t = strip_inline_comment(raw).trim();
    if t.len() >= 2 && t.starts_with('\'') && t.ends_with('\'') {
        t[1..t.len() - 1].replace("''", "'")
    } else if t.len() >= 2 && t.starts_with('"') && t.ends_with('"') {
        unescape_double_quoted(&t[1..t.len() - 1])
    } else {
        t.to_string()
    }
}

fn ends_with_closing_single_quote(s: &str) -> bool {
    let count = s.chars().rev().take_while(|&c| c == '\'').count();
    count % 2 == 1
}

fn ends_with_unescaped_double_quote(s: &str) -> bool {
    let Some(prefix) = s.strip_suffix('"') else {
        return false;
    };
    let backslashes = prefix.chars().rev().take_while(|&c| c == '\\').count();
    backslashes % 2 == 0
}

fn is_block_scalar_header(val: &str) -> bool {
    let v = strip_inline_comment(val).trim();
    if v.is_empty() {
        return false;
    }
    let mut chars = v.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    if first != '|' && first != '>' {
        return false;
    }
    chars.all(|c| matches!(c, '-' | '+' | '0'..='9'))
}

fn format_yaml_scalar(val: &str) -> String {
    let needs_quote = val.is_empty()
        || val != val.trim()
        || matches!(
            val.to_ascii_lowercase().as_str(),
            "true" | "false" | "null" | "~" | "yes" | "no" | "on" | "off"
        )
        || val.starts_with(['-', '?', ':', ',', '[', ']', '{', '}', '#', '&', '*', '!', '|', '>', '\'', '"', '%', '@', '`'])
        || val.contains(": ")
        || val.contains(" #")
        || val.ends_with(':')
        || val.contains(['\n', '\r', '\t']);
    if needs_quote {
        format!("'{}'", val.replace('\'', "''"))
    } else {
        val.to_string()
    }
}

fn collapse_preview(prompt: &str, max_chars: usize) -> (String, usize) {
    let trimmed = prompt.trim();
    let total = trimmed.chars().count();
    let collapsed = trimmed
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ");
    let mut preview: String = collapsed.chars().take(max_chars).collect();
    if collapsed.chars().count() > max_chars {
        preview.push('…');
    }
    (preview, total)
}

/// Parses `personas.yaml` into a structured `PersonasSnapshot`.
pub fn parse_personas_yaml(content: &str) -> PersonasSnapshot {
    let mut active = String::new();
    let mut presets: Vec<PersonaSummary> = Vec::new();
    let mut in_presets = false;
    let mut entry_indent: Option<usize> = None;
    let mut field_indent: Option<usize> = None;

    let mut cur_name: Option<String> = None;
    let mut cur_id = String::new();
    let mut cur_desc = String::new();
    let mut cur_greeting = String::new();
    let mut cur_prompt = String::new();
    let mut collect_mode = PromptCollectMode::None;
    let mut prompt_indent: Option<usize> = None;
    let mut prompt_parent_indent = 0usize;

    let flush = |presets: &mut Vec<PersonaSummary>,
                 active: &str,
                 cur_name: &mut Option<String>,
                 cur_id: &mut String,
                 cur_desc: &mut String,
                 cur_greeting: &mut String,
                 cur_prompt: &mut String| {
        if let Some(name) = cur_name.take() {
            let (preview, prompt_chars) = collapse_preview(cur_prompt, 120);
            presets.push(PersonaSummary {
                active: name == active,
                name,
                id: std::mem::take(cur_id),
                description: std::mem::take(cur_desc),
                greeting: std::mem::take(cur_greeting),
                prompt_preview: preview,
                prompt_chars,
            });
            cur_prompt.clear();
        }
    };

    for raw_line in content.lines() {
        let line = raw_line.trim_end_matches('\r');
        let trimmed = line.trim();
        let indent = line.len() - line.trim_start_matches(' ').len();

        if collect_mode != PromptCollectMode::None {
            if trimmed.is_empty() {
                cur_prompt.push('\n');
                continue;
            }
            let min_indent = prompt_indent.unwrap_or(prompt_parent_indent + 1);
            if indent >= min_indent {
                let effective_indent = *prompt_indent.get_or_insert(indent);
                if !cur_prompt.is_empty() && !cur_prompt.ends_with('\n') {
                    cur_prompt.push('\n');
                }
                let slice_start = effective_indent.min(indent);
                let seg = line[slice_start..].trim_end();
                match collect_mode {
                    PromptCollectMode::SingleQuoted => {
                        let seg_no_comment = strip_inline_comment(seg);
                        if ends_with_closing_single_quote(seg_no_comment) {
                            let inner = &seg_no_comment[..seg_no_comment.len() - 1];
                            cur_prompt.push_str(&inner.replace("''", "'"));
                            collect_mode = PromptCollectMode::None;
                            prompt_indent = None;
                        } else {
                            cur_prompt.push_str(&seg.replace("''", "'"));
                        }
                    }
                    PromptCollectMode::DoubleQuoted => {
                        let seg_no_comment = strip_inline_comment(seg);
                        if ends_with_unescaped_double_quote(seg_no_comment) {
                            let inner = &seg_no_comment[..seg_no_comment.len() - 1];
                            cur_prompt.push_str(&unescape_double_quoted(inner));
                            collect_mode = PromptCollectMode::None;
                            prompt_indent = None;
                        } else {
                            cur_prompt.push_str(&unescape_double_quoted(seg));
                        }
                    }
                    PromptCollectMode::Block => {
                        cur_prompt.push_str(seg);
                    }
                    PromptCollectMode::None => {}
                }
                continue;
            } else {
                collect_mode = PromptCollectMode::None;
                prompt_indent = None;
            }
        }

        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }

        if indent == 0 {
            if let Some(rest) = trimmed.strip_prefix("active:") {
                active = unquote_yaml_scalar(rest);
                in_presets = false;
            } else {
                let clean_top = strip_inline_comment(trimmed).trim();
                in_presets = clean_top == "presets:";
                if in_presets {
                    entry_indent = None;
                    field_indent = None;
                }
            }
            continue;
        }

        if !in_presets {
            continue;
        }

        let clean_line = strip_inline_comment(trimmed).trim();
        let is_entry = match entry_indent {
            None => clean_line.ends_with(':'),
            Some(ei) => indent == ei && clean_line.ends_with(':'),
        };
        if is_entry {
            entry_indent.get_or_insert(indent);
            field_indent = None;
            flush(
                &mut presets,
                &active,
                &mut cur_name,
                &mut cur_id,
                &mut cur_desc,
                &mut cur_greeting,
                &mut cur_prompt,
            );
            let key = unquote_yaml_scalar(clean_line.trim_end_matches(':'));
            if !key.is_empty() {
                cur_name = Some(key);
            }
            continue;
        }

        let expected_field = match (entry_indent, field_indent) {
            (Some(ei), None) if indent > ei => {
                field_indent = Some(indent);
                true
            }
            (_, Some(fi)) => indent == fi,
            _ => false,
        };
        if expected_field && cur_name.is_some() {
            if let Some((k, v)) = trimmed.split_once(':') {
                let key = k.trim();
                let val_raw = v.trim();
                let val = strip_inline_comment(val_raw).trim();
                match key {
                    "id" => cur_id = unquote_yaml_scalar(val_raw),
                    "description" => cur_desc = unquote_yaml_scalar(val_raw),
                    "greeting" => cur_greeting = unquote_yaml_scalar(val_raw),
                    "prompt" => {
                        prompt_parent_indent = indent;
                        prompt_indent = None;
                        if is_block_scalar_header(val_raw) {
                            cur_prompt.clear();
                            collect_mode = PromptCollectMode::Block;
                        } else if val.starts_with('\'')
                            && (val.len() == 1 || !ends_with_closing_single_quote(&val[1..]))
                        {
                            cur_prompt = val[1..].replace("''", "'");
                            collect_mode = PromptCollectMode::SingleQuoted;
                        } else if val.starts_with('"')
                            && (val.len() == 1 || !ends_with_unescaped_double_quote(&val[1..]))
                        {
                            cur_prompt = unescape_double_quoted(&val[1..]);
                            collect_mode = PromptCollectMode::DoubleQuoted;
                        } else {
                            cur_prompt = unquote_yaml_scalar(val_raw);
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    flush(
        &mut presets,
        &active,
        &mut cur_name,
        &mut cur_id,
        &mut cur_desc,
        &mut cur_greeting,
        &mut cur_prompt,
    );

    for p in &mut presets {
        p.active = !active.is_empty() && p.name == active;
    }

    PersonasSnapshot { active, presets }
}

/// Reads and parses `<home>/personas.yaml`.
pub fn load_personas(home: &Path) -> Result<PersonasSnapshot, String> {
    let path = home.join("personas.yaml");
    let raw = read_text_utf8_strip_bom(&path)
        .map_err(|e| format!("无法读取 {}: {e}", path.display()))?;
    Ok(parse_personas_yaml(&raw))
}

/// Safely switches the top-level `active:` persona in `<home>/personas.yaml` with `.bak` backup.
pub fn set_active_persona(home: &Path, target_name: &str) -> Result<PersonasSnapshot, String> {
    let wanted = target_name.trim();
    if wanted.is_empty() {
        return Err("人设名称不能为空。".to_string());
    }
    let path = home.join("personas.yaml");
    let raw = read_text_utf8_strip_bom(&path)
        .map_err(|e| format!("无法读取 {}: {e}", path.display()))?;
    let snap = parse_personas_yaml(&raw);
    let matched = snap
        .presets
        .iter()
        .find(|p| p.name == wanted || p.id == wanted)
        .map(|p| p.name.clone())
        .ok_or_else(|| format!("未找到人设预设：{wanted}"))?;
    let formatted_active = format_yaml_scalar(&matched);

    let mut replaced = false;
    let mut out_lines: Vec<String> = Vec::new();
    for line in raw.lines() {
        let clean = line.trim_end_matches('\r');
        if !clean.starts_with(' ') && clean.trim_start().starts_with("active:") && !replaced {
            out_lines.push(format!("active: {formatted_active}"));
            replaced = true;
        } else {
            out_lines.push(clean.to_string());
        }
    }
    if !replaced {
        out_lines.insert(0, format!("active: {formatted_active}"));
    }
    let mut updated = out_lines.join("\n");
    if !updated.ends_with('\n') {
        updated.push('\n');
    }

    // Write backup & atomic replace
    let bak = path.with_extension("yaml.bak");
    let _ = fs::copy(&path, &bak);
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = path.with_file_name(format!(".personas.yaml.tmp.{}.{stamp}", std::process::id()));
    {
        let mut f = fs::File::create(&tmp).map_err(|e| format!("创建临时文件失败: {e}"))?;
        f.write_all(updated.as_bytes())
            .and_then(|_| f.sync_all())
            .map_err(|e| format!("写入临时文件失败: {e}"))?;
    }
    if let Err(e) = fs::rename(&tmp, &path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("替换 personas.yaml 失败: {e}"));
    }
    Ok(parse_personas_yaml(&updated))
}

fn write_personas_atomic(path: &Path, content: &str) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        let _ = fs::create_dir_all(parent);
    }
    if path.is_file() {
        let bak = path.with_extension("yaml.bak");
        let _ = fs::copy(path, &bak);
    }
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let tmp = path.with_file_name(format!(".personas.yaml.tmp.{}.{stamp}", std::process::id()));
    {
        let mut f = fs::File::create(&tmp).map_err(|e| format!("创建临时文件失败: {e}"))?;
        f.write_all(content.as_bytes())
            .and_then(|_| f.sync_all())
            .map_err(|e| format!("写入临时文件失败: {e}"))?;
    }
    if let Err(e) = fs::rename(&tmp, path) {
        let _ = fs::remove_file(&tmp);
        return Err(format!("替换 personas.yaml 失败: {e}"));
    }
    Ok(())
}

/// Parses inline (`[a, b]`) or block (`- a`) YAML tag list inside a preset.
fn parse_inline_tags(val: &str) -> Vec<String> {
    let t = strip_inline_comment(val).trim();
    if let Some(inner) = t.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
        return inner
            .split(',')
            .map(unquote_yaml_scalar)
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
    }
    Vec::new()
}

/// Parses full persona details (including full `prompt` and `tags`) from `personas.yaml`.
pub fn parse_personas_detailed(raw: &str) -> PersonasDetailedSnapshot {
    let mut active = String::new();
    let mut presets: Vec<PersonaDetail> = Vec::new();

    let mut in_presets = false;
    let mut preset_key_indent: Option<usize> = None;
    let mut field_indent: Option<usize> = None;
    let mut collect_mode = PromptCollectMode::None;
    let mut prompt_parent_indent: usize = 0;
    let mut prompt_indent: Option<usize> = None;
    let mut in_tags_list = false;
    let mut tags_parent_indent: usize = 0;

    let mut cur_name: Option<String> = None;
    let mut cur_id = String::new();
    let mut cur_desc = String::new();
    let mut cur_greeting = String::new();
    let mut cur_prompt = String::new();
    let mut cur_tags: Vec<String> = Vec::new();

    let flush = |presets: &mut Vec<PersonaDetail>,
                 active: &str,
                 cur_name: &mut Option<String>,
                 cur_id: &mut String,
                 cur_desc: &mut String,
                 cur_greeting: &mut String,
                 cur_prompt: &mut String,
                 cur_tags: &mut Vec<String>| {
        if let Some(name) = cur_name.take() {
            let prompt = cur_prompt.trim_end().to_string();
            presets.push(PersonaDetail {
                active: !active.is_empty() && name == active,
                name,
                id: std::mem::take(cur_id),
                description: std::mem::take(cur_desc),
                greeting: std::mem::take(cur_greeting),
                prompt,
                tags: std::mem::take(cur_tags),
            });
            cur_prompt.clear();
        }
    };

    for raw_line in raw.lines() {
        let line = raw_line.trim_end_matches('\r');
        let trimmed = line.trim();
        let indent = line.bytes().take_while(|&b| b == b' ').count();

        if collect_mode != PromptCollectMode::None {
            match collect_mode {
                PromptCollectMode::Block => {
                    if trimmed.is_empty() {
                        if prompt_indent.is_some() {
                            cur_prompt.push('\n');
                        }
                        continue;
                    }
                    if indent > prompt_parent_indent {
                        let base = *prompt_indent.get_or_insert(indent);
                        let slice_at = base.min(indent).min(line.len());
                        if !cur_prompt.is_empty() && !cur_prompt.ends_with('\n') {
                            cur_prompt.push('\n');
                        }
                        cur_prompt.push_str(&line[slice_at..]);
                        continue;
                    }
                    collect_mode = PromptCollectMode::None;
                }
                PromptCollectMode::SingleQuoted => {
                    if trimmed.is_empty() {
                        cur_prompt.push('\n');
                        continue;
                    }
                    if indent > prompt_parent_indent {
                        let seg = strip_inline_comment(trimmed).trim();
                        if ends_with_closing_single_quote(seg) {
                            cur_prompt.push(' ');
                            cur_prompt.push_str(&seg[..seg.len() - 1].replace("''", "'"));
                            collect_mode = PromptCollectMode::None;
                        } else {
                            cur_prompt.push(' ');
                            cur_prompt.push_str(&seg.replace("''", "'"));
                        }
                        continue;
                    }
                    collect_mode = PromptCollectMode::None;
                }
                PromptCollectMode::DoubleQuoted => {
                    if trimmed.is_empty() {
                        cur_prompt.push('\n');
                        continue;
                    }
                    if indent > prompt_parent_indent {
                        let seg = strip_inline_comment(trimmed).trim();
                        if ends_with_unescaped_double_quote(seg) {
                            cur_prompt.push(' ');
                            cur_prompt.push_str(&unescape_double_quoted(&seg[..seg.len() - 1]));
                            collect_mode = PromptCollectMode::None;
                        } else {
                            cur_prompt.push(' ');
                            cur_prompt.push_str(&unescape_double_quoted(seg));
                        }
                        continue;
                    }
                    collect_mode = PromptCollectMode::None;
                }
                PromptCollectMode::None => {}
            }
        }

        if in_tags_list {
            if trimmed.is_empty() || trimmed.starts_with('#') {
                continue;
            }
            if indent >= tags_parent_indent && (trimmed.starts_with("- ") || trimmed == "-") {
                let item = unquote_yaml_scalar(trimmed.strip_prefix('-').unwrap_or("").trim());
                if !item.is_empty() {
                    cur_tags.push(item);
                }
                continue;
            }
            in_tags_list = false;
        }

        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }

        if indent == 0 {
            if let Some((k, v)) = trimmed.split_once(':') {
                let key = k.trim();
                let val = v.trim();
                if key == "active" {
                    active = unquote_yaml_scalar(val);
                    continue;
                }
                if key == "presets" {
                    in_presets = true;
                    preset_key_indent = None;
                    field_indent = None;
                    continue;
                }
                if in_presets {
                    flush(
                        &mut presets,
                        &active,
                        &mut cur_name,
                        &mut cur_id,
                        &mut cur_desc,
                        &mut cur_greeting,
                        &mut cur_prompt,
                        &mut cur_tags,
                    );
                    in_presets = false;
                }
            }
            continue;
        }

        if !in_presets {
            continue;
        }

        let is_preset_header = match preset_key_indent {
            None => true,
            Some(pi) => indent == pi,
        };
        if is_preset_header && trimmed.ends_with(':') {
            let key_part = trimmed.strip_suffix(':').unwrap_or("").trim();
            if !key_part.is_empty() {
                flush(
                    &mut presets,
                    &active,
                    &mut cur_name,
                    &mut cur_id,
                    &mut cur_desc,
                    &mut cur_greeting,
                    &mut cur_prompt,
                    &mut cur_tags,
                );
                preset_key_indent = Some(indent);
                field_indent = None;
                cur_name = Some(unquote_yaml_scalar(key_part));
                continue;
            }
        }

        let expected_field = match (preset_key_indent, field_indent) {
            (Some(pi), None) if indent > pi => {
                field_indent = Some(indent);
                true
            }
            (_, Some(fi)) => indent == fi,
            _ => false,
        };
        if expected_field && cur_name.is_some() {
            if let Some((k, v)) = trimmed.split_once(':') {
                let key = k.trim();
                let val_raw = v.trim();
                let val = strip_inline_comment(val_raw).trim();
                match key {
                    "id" => cur_id = unquote_yaml_scalar(val_raw),
                    "description" => cur_desc = unquote_yaml_scalar(val_raw),
                    "greeting" => cur_greeting = unquote_yaml_scalar(val_raw),
                    "tags" => {
                        cur_tags.clear();
                        if val.is_empty() {
                            in_tags_list = true;
                            tags_parent_indent = indent;
                        } else {
                            cur_tags = parse_inline_tags(val_raw);
                        }
                    }
                    "prompt" => {
                        prompt_parent_indent = indent;
                        prompt_indent = None;
                        if is_block_scalar_header(val_raw) {
                            cur_prompt.clear();
                            collect_mode = PromptCollectMode::Block;
                        } else if val.starts_with('\'')
                            && (val.len() == 1 || !ends_with_closing_single_quote(&val[1..]))
                        {
                            cur_prompt = val[1..].replace("''", "'");
                            collect_mode = PromptCollectMode::SingleQuoted;
                        } else if val.starts_with('"')
                            && (val.len() == 1 || !ends_with_unescaped_double_quote(&val[1..]))
                        {
                            cur_prompt = unescape_double_quoted(&val[1..]);
                            collect_mode = PromptCollectMode::DoubleQuoted;
                        } else {
                            cur_prompt = unquote_yaml_scalar(val_raw);
                        }
                    }
                    _ => {}
                }
            }
        }
    }

    flush(
        &mut presets,
        &active,
        &mut cur_name,
        &mut cur_id,
        &mut cur_desc,
        &mut cur_greeting,
        &mut cur_prompt,
        &mut cur_tags,
    );

    for p in &mut presets {
        p.active = !active.is_empty() && p.name == active;
    }

    PersonasDetailedSnapshot { active, presets }
}

/// Reads and parses `<home>/personas.yaml` with full prompt bodies and tags.
pub fn load_personas_detailed(home: &Path) -> PersonasDetailedSnapshot {
    let path = home.join("personas.yaml");
    let Ok(raw) = read_text_utf8_strip_bom(&path) else {
        return PersonasDetailedSnapshot::default();
    };
    parse_personas_detailed(&raw)
}

/// Finds the `[start, end)` line slice of a named preset block inside `presets:`.
fn find_preset_block_lines(lines: &[String], target_name: &str) -> Option<(usize, usize, usize, usize)> {
    // Returns (start_line, end_line_exclusive, key_indent, field_indent)
    let mut in_presets = false;
    let mut preset_key_indent: Option<usize> = None;
    let mut matched_start: Option<usize> = None;
    let mut matched_field_indent: Option<usize> = None;

    for (i, line) in lines.iter().enumerate() {
        let trimmed = line.trim();
        let indent = line.bytes().take_while(|&b| b == b' ').count();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        if indent == 0 {
            if let Some((k, _)) = trimmed.split_once(':') {
                if k.trim() == "presets" {
                    in_presets = true;
                    preset_key_indent = None;
                    continue;
                }
                if in_presets {
                    if let Some(st) = matched_start {
                        let ki = preset_key_indent.unwrap_or(2);
                        return Some((st, i, ki, matched_field_indent.unwrap_or(ki + 2)));
                    }
                    in_presets = false;
                }
            }
            continue;
        }
        if !in_presets {
            continue;
        }
        let is_header = match preset_key_indent {
            None => true,
            Some(pi) => indent == pi,
        };
        if is_header && trimmed.ends_with(':') {
            let key_raw = trimmed.strip_suffix(':').unwrap_or("").trim();
            if !key_raw.is_empty() {
                if let Some(st) = matched_start {
                    let ki = preset_key_indent.unwrap_or(2);
                    return Some((st, i, ki, matched_field_indent.unwrap_or(ki + 2)));
                }
                let ki = *preset_key_indent.get_or_insert(indent);
                if unquote_yaml_scalar(key_raw) == target_name {
                    matched_start = Some(i);
                    matched_field_indent = None;
                }
                let _ = ki;
                continue;
            }
        }
        if matched_start.is_some() && matched_field_indent.is_none() {
            if let Some(ki) = preset_key_indent {
                if indent > ki {
                    matched_field_indent = Some(indent);
                }
            }
        }
    }
    if let Some(st) = matched_start {
        let ki = preset_key_indent.unwrap_or(2);
        return Some((st, lines.len(), ki, matched_field_indent.unwrap_or(ki + 2)));
    }
    None
}

fn format_prompt_field(field_pad: &str, prompt: &str) -> Vec<String> {
    let clean = prompt.replace("\r\n", "\n").replace('\r', "\n");
    if !clean.contains('\n') {
        vec![format!("{field_pad}prompt: {}", format_yaml_scalar(&clean))]
    } else {
        let mut out = vec![format!("{field_pad}prompt: |-")];
        let body_pad = format!("{field_pad}  ");
        for line in clean.split('\n') {
            if line.is_empty() {
                out.push(String::new());
            } else {
                out.push(format!("{body_pad}{line}"));
            }
        }
        out
    }
}

fn format_tags_field(field_pad: &str, tags: &[String]) -> Vec<String> {
    let clean: Vec<&str> = tags
        .iter()
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .collect();
    if clean.is_empty() {
        return vec![format!("{field_pad}tags: []")];
    }
    let mut out = vec![format!("{field_pad}tags:")];
    for t in clean {
        out.push(format!("{field_pad}- {}", format_yaml_scalar(t)));
    }
    out
}

fn extract_preserved_preset_lines(block: &[String], field_indent: usize) -> (String, Vec<String>) {
    let mut existing_id = String::new();
    let mut preserved = Vec::new();
    let managed = ["id", "name", "description", "greeting", "prompt", "tags"];
    let mut i = 1; // skip header line
    while i < block.len() {
        let line = &block[i];
        let trimmed = line.trim();
        let indent = line.bytes().take_while(|&b| b == b' ').count();
        if trimmed.is_empty() {
            i += 1;
            continue;
        }
        if indent == field_indent {
            if let Some((k, v)) = trimmed.split_once(':') {
                let key = k.trim();
                if key == "id" {
                    existing_id = unquote_yaml_scalar(v.trim());
                }
                if managed.contains(&key) {
                    i += 1;
                    while i < block.len() {
                        let sub = &block[i];
                        let sub_trim = sub.trim();
                        let sub_ind = sub.bytes().take_while(|&b| b == b' ').count();
                        if sub_trim.is_empty()
                            || sub_ind > field_indent
                            || (sub_ind == field_indent && sub_trim.starts_with('-'))
                        {
                            i += 1;
                        } else {
                            break;
                        }
                    }
                    continue;
                }
                // Preserve unknown/extra field and any indented/list continuation lines.
                preserved.push(line.clone());
                i += 1;
                while i < block.len() {
                    let sub = &block[i];
                    let sub_trim = sub.trim();
                    let sub_ind = sub.bytes().take_while(|&b| b == b' ').count();
                    if sub_trim.is_empty()
                        || sub_ind > field_indent
                        || (sub_ind == field_indent && sub_trim.starts_with('-'))
                    {
                        preserved.push(sub.clone());
                        i += 1;
                    } else {
                        break;
                    }
                }
                continue;
            }
        }
        i += 1;
    }
    (existing_id, preserved)
}

fn build_preset_block_lines(
    key_indent: usize,
    field_indent: usize,
    id: &str,
    edit: &PersonaEdit,
    extra_lines: &[String],
) -> Vec<String> {
    let key_pad = " ".repeat(key_indent);
    let field_pad = " ".repeat(field_indent);
    let mut out = vec![
        format!("{key_pad}{}:", format_yaml_scalar(edit.name.trim())),
        format!("{field_pad}id: {}", format_yaml_scalar(id)),
        format!("{field_pad}name: {}", format_yaml_scalar(edit.name.trim())),
        format!(
            "{field_pad}description: {}",
            format_yaml_scalar(edit.description.trim())
        ),
        format!(
            "{field_pad}greeting: {}",
            format_yaml_scalar(edit.greeting.trim())
        ),
    ];
    out.extend(format_prompt_field(&field_pad, &edit.prompt));
    out.extend(format_tags_field(&field_pad, &edit.tags));
    out.extend(extra_lines.iter().cloned());
    out
}

/// Creates or updates a persona preset inside `<home>/personas.yaml` atomically with `.bak` backup.
pub fn upsert_persona(
    path: &Path,
    original_name: Option<&str>,
    edit: &PersonaEdit,
) -> Result<PersonasDetailedSnapshot, String> {
    let clean_name = edit.name.trim();
    if clean_name.is_empty() || clean_name.contains('\n') || clean_name.contains('\r') {
        return Err("人设名称不能为空，且不能包含换行符。".to_string());
    }
    if edit.prompt.trim().is_empty() {
        return Err("系统提示词 (prompt) 不能为空。".to_string());
    }

    let raw = if path.is_file() {
        read_text_utf8_strip_bom(path).map_err(|e| format!("无法读取 {}: {e}", path.display()))?
    } else {
        "active: ''\npresets:\n".to_string()
    };
    let existing = parse_personas_detailed(&raw);
    let mut lines: Vec<String> = raw
        .lines()
        .map(|l| l.trim_end_matches('\r').to_string())
        .collect();

    let rename_from_active = original_name
        .map(|old| !existing.active.is_empty() && existing.active == old && old != clean_name)
        .unwrap_or(false);

    if let Some(old_name) = original_name {
        if old_name != clean_name && existing.presets.iter().any(|p| p.name == clean_name) {
            return Err(format!("已存在名为「{clean_name}」的人设预设。"));
        }
        let Some((st, ed, ki, fi)) = find_preset_block_lines(&lines, old_name) else {
            return Err(format!("未找到要修改的人设预设：{old_name}"));
        };
        let (existing_id, preserved) = extract_preserved_preset_lines(&lines[st..ed], fi);
        let id = if existing_id.is_empty() {
            crate::crypto_random_hex(8)
        } else {
            existing_id
        };
        let new_block = build_preset_block_lines(ki, fi, &id, edit, &preserved);
        lines.splice(st..ed, new_block);
    } else {
        if existing.presets.iter().any(|p| p.name == clean_name) {
            return Err(format!("已存在名为「{clean_name}」的人设预设。"));
        }
        let id = crate::crypto_random_hex(8);
        let has_presets_key = lines
            .iter()
            .any(|l| !l.starts_with(' ') && l.trim_start().starts_with("presets:"));
        if !has_presets_key {
            lines.push("presets:".to_string());
        }
        let (ki, fi) = existing
            .presets
            .first()
            .and_then(|p| find_preset_block_lines(&lines, &p.name))
            .map(|(_, _, k, f)| (k, f))
            .unwrap_or((2, 4));
        let new_block = build_preset_block_lines(ki, fi, &id, edit, &[]);
        // Insert right at the end of the presets: section.
        let mut insert_at = lines.len();
        let mut in_presets = false;
        for (i, line) in lines.iter().enumerate() {
            let trimmed = line.trim();
            let indent = line.bytes().take_while(|&b| b == b' ').count();
            if trimmed.is_empty() || trimmed.starts_with('#') {
                continue;
            }
            if indent == 0 {
                if trimmed.starts_with("presets:") {
                    in_presets = true;
                } else if in_presets {
                    insert_at = i;
                    break;
                }
            }
        }
        lines.splice(insert_at..insert_at, new_block);
    }

    if edit.set_active || rename_from_active || existing.active.is_empty() {
        let formatted_active = format_yaml_scalar(clean_name);
        let mut replaced = false;
        for line in &mut lines {
            if !line.starts_with(' ') && line.trim_start().starts_with("active:") && !replaced {
                *line = format!("active: {formatted_active}");
                replaced = true;
            }
        }
        if !replaced {
            lines.insert(0, format!("active: {formatted_active}"));
        }
    }

    let mut updated = lines.join("\n");
    if !updated.ends_with('\n') {
        updated.push('\n');
    }
    write_personas_atomic(path, &updated)?;
    Ok(parse_personas_detailed(&updated))
}

/// Deletes a persona preset from `<home>/personas.yaml` (refuses deleting active or sole preset).
pub fn delete_persona(path: &Path, name: &str) -> Result<PersonasDetailedSnapshot, String> {
    let target = name.trim();
    if target.is_empty() {
        return Err("人设名称不能为空。".to_string());
    }
    let raw =
        read_text_utf8_strip_bom(path).map_err(|e| format!("无法读取 {}: {e}", path.display()))?;
    let existing = parse_personas_detailed(&raw);
    if existing.active == target {
        return Err("不能删除当前正在生效的人设，请先切换到其他人设。".to_string());
    }
    if existing.presets.len() <= 1 {
        return Err("至少需要保留一个人设预设。".to_string());
    }
    let mut lines: Vec<String> = raw
        .lines()
        .map(|l| l.trim_end_matches('\r').to_string())
        .collect();
    let Some((st, ed, _, _)) = find_preset_block_lines(&lines, target) else {
        return Err(format!("未找到人设预设：{target}"));
    };
    lines.drain(st..ed);
    let mut updated = lines.join("\n");
    if !updated.ends_with('\n') {
        updated.push('\n');
    }
    write_personas_atomic(path, &updated)?;
    Ok(parse_personas_detailed(&updated))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;

    #[test]
    fn parses_and_switches_personas_yaml_atomically() {
        let tmp = env::temp_dir().join(format!("qqbot_personas_test_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let sample = "\
active: 雪村樱吹雪
presets:
  雪村樱吹雪:
    id: id_a
    description: 活泼妹妹
    greeting: 嗨
    prompt: 你是樱吹雪。
  全栈架构师:
    id: id_b
    description: 严谨工程师
    greeting: 你好
    prompt: |
      第一行
      第二行
";
        fs::write(tmp.join("personas.yaml"), sample).unwrap();
        let snap = load_personas(&tmp).unwrap();
        assert_eq!(snap.active, "雪村樱吹雪");
        assert_eq!(snap.presets.len(), 2);
        assert!(snap.presets[0].active);
        assert_eq!(snap.presets[1].id, "id_b");
        assert!(snap.presets[1].prompt_preview.contains("第一行"));

        let switched = set_active_persona(&tmp, "id_b").unwrap();
        assert_eq!(switched.active, "全栈架构师");
        assert!(switched.presets[1].active);
        assert!(tmp.join("personas.yaml.bak").is_file());
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn handles_adversarial_yaml_quotes_four_space_indent_and_special_names() {
        let tmp = env::temp_dir().join(format!("qqbot_personas_adv_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let sample = "\
active: '角色: A #1' # inline comment
presets:
    '角色: A #1':
        id: id_special
        description: '含冒号: 与 # 号'
        prompt: '第一行
            结尾带单引号 '''
    双引号测试:
        id: id_dq
        description: \"双引号\\n换行\"
        prompt: \"行一
            带\\\"引号\\\"行二\"
    块标量测试:
        id: id_blk
        prompt: |+2
          块第一行
          块第二行
";
        fs::write(tmp.join("personas.yaml"), sample).unwrap();
        let snap = load_personas(&tmp).unwrap();
        assert_eq!(snap.active, "角色: A #1");
        assert_eq!(snap.presets.len(), 3, "got presets: {:?}", snap.presets);
        assert_eq!(snap.presets[0].name, "角色: A #1");
        assert!(snap.presets[0].prompt_preview.contains("结尾带单引号 '"));
        assert_eq!(snap.presets[1].name, "双引号测试");
        assert!(snap.presets[1].prompt_preview.contains("带\"引号\"行二"));
        assert_eq!(snap.presets[2].name, "块标量测试");
        assert!(snap.presets[2].prompt_preview.contains("块第二行"));

        // Switch to special-char persona and confirm valid quoted YAML round-trip
        let switched = set_active_persona(&tmp, "id_special").unwrap();
        assert_eq!(switched.active, "角色: A #1");
        let written = fs::read_to_string(tmp.join("personas.yaml")).unwrap();
        assert!(written.starts_with("active: '角色: A #1'\n"), "written:\n{written}");
        let reloaded = load_personas(&tmp).unwrap();
        assert_eq!(reloaded.active, "角色: A #1");
        assert!(reloaded.presets[0].active);
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn persona_crud_create_update_rename_preserve_extras_and_delete() {
        let tmp = env::temp_dir().join(format!("qqbot_personas_crud_{}", std::process::id()));
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();
        let path = tmp.join("personas.yaml");
        let sample = "\
active: 甲
presets:
  甲:
    id: fixed_id_a
    name: 甲
    description: 初始描述
    greeting: 你好
    prompt: 你是甲。
    tags:
    - 温柔
    - 猫娘
    avatar: avatars/a.png
    gemini_gem_url: https://gemini.google.com/gem/abc
    webchat_injection_mode: auto
";
        fs::write(&path, sample).unwrap();

        // Create new preset
        let after_create = upsert_persona(
            &path,
            None,
            &PersonaEdit {
                name: "乙: #2".to_string(),
                description: "第二个".to_string(),
                greeting: "嗨".to_string(),
                prompt: "第一行\n第二行".to_string(),
                tags: vec!["测试".to_string(), "助手".to_string()],
                set_active: false,
            },
        )
        .unwrap();
        assert_eq!(after_create.presets.len(), 2);
        assert_eq!(after_create.active, "甲");
        assert_eq!(after_create.presets[1].tags, vec!["测试", "助手"]);
        assert!(after_create.presets[1].prompt.contains("第一行\n第二行"));

        // Rename active preset & verify extra fields preserved
        let after_rename = upsert_persona(
            &path,
            Some("甲"),
            &PersonaEdit {
                name: "甲改".to_string(),
                description: "新描述".to_string(),
                greeting: "晚安".to_string(),
                prompt: "你是甲改。".to_string(),
                tags: vec!["元气".to_string()],
                set_active: false,
            },
        )
        .unwrap();
        assert_eq!(after_rename.active, "甲改");
        let saved = fs::read_to_string(&path).unwrap();
        assert!(saved.contains("id: fixed_id_a"));
        assert!(saved.contains("avatar: avatars/a.png"));
        assert!(saved.contains("gemini_gem_url: https://gemini.google.com/gem/abc"));
        assert!(saved.contains("webchat_injection_mode: auto"));

        // Deleting active preset must fail
        assert!(delete_persona(&path, "甲改").is_err());

        // Deleting non-active preset succeeds
        let after_del = delete_persona(&path, "乙: #2").unwrap();
        assert_eq!(after_del.presets.len(), 1);
        assert_eq!(after_del.presets[0].name, "甲改");

        let _ = fs::remove_dir_all(&tmp);
    }
}
