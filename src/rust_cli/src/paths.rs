//! Path resolution, LF-normalized BOM decoding, and top-level YAML `runtime_database_path` lookup
//! delegating to `qqbot_core::config`.

use qqbot_core::config::{
    decode_text_auto_bom, read_text_utf8_strip_bom, strip_yaml_inline_comment,
};
use std::path::{Path, PathBuf};

/// Decodes UTF-8/UTF-16 with BOM stripping via `qqbot_core` and normalizes CRLF/CR to LF.
pub(crate) fn decode_text_auto_bom_lf(raw: &[u8]) -> String {
    decode_text_auto_bom(raw)
        .replace("\r\n", "\n")
        .replace('\r', "\n")
}

/// Reads a UTF-8/UTF-16 text file via `qqbot_core` and normalizes CRLF/CR to LF.
pub(crate) fn read_text_utf8_strip_bom_lf(path: &Path) -> std::io::Result<String> {
    let raw = std::fs::read(path)?;
    Ok(decode_text_auto_bom_lf(&raw))
}

pub(crate) fn unquote_yaml_value(raw: &str) -> &str {
    let cleaned = strip_yaml_inline_comment(raw).trim();
    if cleaned.len() >= 2
        && ((cleaned.starts_with('"') && cleaned.ends_with('"'))
            || (cleaned.starts_with('\'') && cleaned.ends_with('\'')))
    {
        &cleaned[1..cleaned.len() - 1]
    } else {
        cleaned
    }
}

pub(crate) fn resolve_existing_path(
    raw: &str,
    primary_dir: &Path,
    fallback_dir: Option<&Path>,
) -> (PathBuf, PathBuf) {
    let p = PathBuf::from(raw);
    if p.is_absolute() {
        return (p, primary_dir.to_path_buf());
    }
    let primary = primary_dir.join(&p);
    if primary.exists() {
        return (primary, primary_dir.to_path_buf());
    }
    if let Some(fb) = fallback_dir {
        let secondary = fb.join(&p);
        if secondary.exists() {
            return (secondary, fb.to_path_buf());
        }
    }
    (primary, primary_dir.to_path_buf())
}

/// Resolves `runtime_database_path` strictly from a top-level (column-0) YAML key.
/// Indented keys under nested sections (e.g. `  runtime_database_path:`) are ignored.
pub(crate) fn resolve_runtime_db_path(
    home: &Path,
    config_override: Option<&str>,
    orig_cwd: &Path,
) -> PathBuf {
    let cfg_path = if let Some(cfg) = config_override {
        resolve_existing_path(cfg, orig_cwd, Some(home)).0
    } else {
        home.join("config.yaml")
    };
    if let Ok(content) = read_text_utf8_strip_bom(&cfg_path) {
        for line in content.lines() {
            // Only column-0 top-level keys qualify; indented keys in other sections are ignored.
            if line.is_empty() || line.starts_with('#') || line.starts_with([' ', '\t']) {
                continue;
            }
            if let Some(rest) = line.strip_prefix("runtime_database_path:") {
                let val = unquote_yaml_value(rest);
                if !val.is_empty() {
                    let p = PathBuf::from(val);
                    let base = cfg_path.parent().unwrap_or(home);
                    return if p.is_absolute() { p } else { base.join(p) };
                }
            }
        }
    }
    home.join("data").join("runtime.sqlite3")
}

pub(crate) fn absolutize_caller_path_args(
    args: &[String],
    orig_cwd: &Path,
    home: Option<&Path>,
) -> Vec<String> {
    let Some(h) = home else {
        return args.to_vec();
    };
    if h == orig_cwd {
        return args.to_vec();
    }
    const PATH_FLAGS: [&str; 11] = [
        "--config",
        "--context-file",
        "--text-file",
        "--task-file",
        "--content-file",
        "--prompt-file",
        "--lyrics-file",
        "--files-from",
        "--params-file",
        "--file",
        "--output",
    ];
    let resolve_val = |flag: &str, val: &str| -> String {
        let p = PathBuf::from(val);
        if p.is_absolute() || val.is_empty() {
            return val.to_string();
        }
        let cand = orig_cwd.join(&p);
        if flag == "--output" || cand.exists() {
            return cand.to_string_lossy().to_string();
        }
        val.to_string()
    };
    let mut out = Vec::with_capacity(args.len());
    let mut idx = 0usize;
    while idx < args.len() {
        let arg = &args[idx];
        let mut matched_eq = false;
        for flag in PATH_FLAGS {
            let prefix = format!("{flag}=");
            if let Some(rest) = arg.strip_prefix(&prefix) {
                out.push(format!("{flag}={}", resolve_val(flag, rest)));
                matched_eq = true;
                break;
            }
        }
        if matched_eq {
            idx += 1;
            continue;
        }
        if PATH_FLAGS.contains(&arg.as_str()) && idx + 1 < args.len() {
            out.push(arg.clone());
            out.push(resolve_val(arg.as_str(), &args[idx + 1]));
            idx += 2;
            continue;
        }
        out.push(arg.clone());
        idx += 1;
    }
    out
}
