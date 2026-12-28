//! Cross-platform CJK font discovery and installation for egui.
//!
//! Ensures Chinese/Japanese/Korean characters in labels, logs, YAML configs,
//! and SQLite previews render cleanly without bundling multi-megabyte font blobs.

use std::fs;
use std::path::{Path, PathBuf};

/// Candidate system font paths ordered by visual clarity for Simplified Chinese UI.
fn candidate_cjk_fonts() -> Vec<PathBuf> {
    let mut paths = Vec::new();
    #[cfg(windows)]
    {
        if let Ok(windir) = std::env::var("WINDIR") {
            let fonts = PathBuf::from(windir).join("Fonts");
            for name in [
                "msyh.ttc",
                "msyh.ttf",
                "msyhl.ttc",
                "simhei.ttf",
                "simsun.ttc",
                "YuGothM.ttc",
                "Deng.ttf",
            ] {
                paths.push(fonts.join(name));
            }
        }
        paths.push(PathBuf::from(r"C:\Windows\Fonts\msyh.ttc"));
        paths.push(PathBuf::from(r"C:\Windows\Fonts\simhei.ttf"));
    }
    #[cfg(target_os = "macos")]
    {
        for p in [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
        ] {
            paths.push(PathBuf::from(p));
        }
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        for p in [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        ] {
            paths.push(PathBuf::from(p));
        }
    }
    paths
}

/// Finds the first readable system CJK font file (if any).
pub fn discover_cjk_font() -> Option<PathBuf> {
    candidate_cjk_fonts()
        .into_iter()
        .find(|p| is_readable_font(p))
}

fn is_readable_font(path: &Path) -> bool {
    fs::metadata(path)
        .map(|m| m.is_file() && m.len() > 16_384)
        .unwrap_or(false)
}

/// Installs the first discovered CJK font into `egui::Context` as a primary fallback
/// for both Proportional and Monospace font families. Returns the loaded font path.
pub fn install_cjk_fonts(ctx: &egui::Context) -> Option<PathBuf> {
    let font_path = discover_cjk_font()?;
    let bytes = fs::read(&font_path).ok()?;
    let mut defs = egui::FontDefinitions::default();
    defs.font_data.insert(
        "system_cjk".to_owned(),
        egui::FontData::from_owned(bytes).into(),
    );
    if let Some(prop) = defs.families.get_mut(&egui::FontFamily::Proportional) {
        prop.insert(0, "system_cjk".to_owned());
    }
    if let Some(mono) = defs.families.get_mut(&egui::FontFamily::Monospace) {
        mono.push("system_cjk".to_owned());
    }
    ctx.set_fonts(defs);
    Some(font_path)
}
