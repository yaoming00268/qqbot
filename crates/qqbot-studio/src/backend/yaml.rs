//! Atomic text writes, `.bak` backup/restore, and defensive YAML syntax checks.

use qqbot_core::config;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static ATOMIC_TMP_SEQ: AtomicU64 = AtomicU64::new(1);

/// Validates YAML text before atomic save so empty/corrupt edits cannot overwrite live configs.
pub fn validate_yaml_text(content: &str, label: &str) -> Result<(), String> {
    if content.trim().is_empty() {
        return Err(format!("{label} 内容为空，已拒绝保存以防误覆盖。"));
    }
    if content.contains('\0') {
        return Err(format!("{label} 包含非法 NUL 控制字符，无法保存。"));
    }
    if content
        .chars()
        .any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t'))
    {
        return Err(format!("{label} 包含非法不可见控制字符，无法保存。"));
    }
    let mut in_block_scalar: Option<usize> = None;
    for (idx, line) in content.lines().enumerate() {
        let trimmed = line.trim();
        let indent = line.len() - line.trim_start().len();
        if let Some(block_indent) = in_block_scalar {
            if trimmed.is_empty() || indent > block_indent {
                continue;
            }
            in_block_scalar = None;
        }
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let leading = &line[..indent];
        if leading.contains('\t') {
            return Err(format!(
                "{label} 第 {} 行使用了 Tab 缩进（YAML 仅允许空格缩进），请修正后再保存。",
                idx + 1
            ));
        }
        // Detect block scalar headers (e.g., `prompt: |`, `prompt: >-`, `- |2`).
        if let Some((_, val)) = trimmed.split_once(':') {
            let v = val.trim();
            if v.starts_with('|') || v.starts_with('>') {
                in_block_scalar = Some(indent);
                continue;
            }
        }
        // Check balanced single/double quotes when a quote opens a YAML scalar value.
        let mut quote: Option<char> = None;
        let mut escaped = false;
        let mut prev: Option<char> = None;
        let mut chars = trimmed.chars().peekable();
        while let Some(ch) = chars.next() {
            match quote {
                Some('"') => {
                    if escaped {
                        escaped = false;
                    } else if ch == '\\' {
                        escaped = true;
                    } else if ch == '"' {
                        quote = None;
                    }
                }
                Some('\'') => {
                    if ch == '\'' {
                        if chars.peek() == Some(&'\'') {
                            chars.next();
                        } else {
                            quote = None;
                        }
                    }
                }
                Some(_) => unreachable!(),
                None => {
                    if ch == '#' && prev.map(|p| p.is_whitespace()).unwrap_or(true) {
                        break;
                    }
                    let can_open_quote = prev
                        .map(|p| p.is_whitespace() || matches!(p, ':' | '[' | '{' | ','))
                        .unwrap_or(true);
                    if can_open_quote && (ch == '"' || ch == '\'') {
                        quote = Some(ch);
                    }
                }
            }
            prev = Some(ch);
        }
        if let Some(q) = quote {
            return Err(format!(
                "{label} 第 {} 行存在未闭合的引号 ({q})，请修正后再保存。",
                idx + 1
            ));
        }
    }
    Ok(())
}

pub fn backup_path_for(path: &Path) -> PathBuf {
    let bak_name = format!(
        "{}.bak",
        path.file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("file")
    );
    path.with_file_name(bak_name)
}

pub fn restore_backup(path: &Path) -> Result<String, String> {
    let bak = backup_path_for(path);
    if !bak.is_file() {
        return Err(format!("未找到备份文件: {}", bak.display()));
    }
    let text = config::read_text_utf8_strip_bom(&bak)
        .map_err(|e| format!("读取备份文件失败: {e}"))?;
    write_text_atomic(path, &text, false)?;
    Ok(text)
}

pub fn write_text_atomic(path: &Path, content: &str, backup: bool) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent).map_err(|e| e.to_string())?;
    }
    if backup && path.is_file() {
        let bak = backup_path_for(path);
        let _ = fs::copy(path, &bak);
    }
    let file_name = path
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("file");
    let seq = ATOMIC_TMP_SEQ.fetch_add(1, Ordering::Relaxed);
    let tmp = path.with_file_name(format!(".{file_name}.tmp.{}.{seq}", std::process::id()));
    fs::write(&tmp, content.as_bytes()).map_err(|e| e.to_string())?;
    fs::rename(&tmp, path).map_err(|e| {
        let _ = fs::remove_file(&tmp);
        e.to_string()
    })
}
