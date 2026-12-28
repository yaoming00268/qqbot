//! Native egui visual theme, accent palettes, and reusable styled UI primitives.

use crate::backend::{AccentColor, StudioPrefs, ThemeMode};
use egui::{Color32, CornerRadius, Margin, RichText, Stroke, Ui, Visuals};

#[derive(Debug, Clone, Copy)]
pub struct Palette {
    pub accent: Color32,
    pub accent_soft: Color32,
    pub ok: Color32,
    pub warn: Color32,
    pub danger: Color32,
    pub muted: Color32,
    pub card_bg: Color32,
    pub card_stroke: Color32,
    pub sidebar_bg: Color32,
}

impl Palette {
    pub fn for_prefs(prefs: &StudioPrefs) -> Self {
        let dark = matches!(prefs.theme, ThemeMode::Dark);
        let accent = match prefs.accent {
            AccentColor::Blue => {
                if dark {
                    Color32::from_rgb(96, 165, 250)
                } else {
                    Color32::from_rgb(37, 99, 235)
                }
            }
            AccentColor::Green => {
                if dark {
                    Color32::from_rgb(52, 211, 153)
                } else {
                    Color32::from_rgb(5, 150, 105)
                }
            }
            AccentColor::Violet => {
                if dark {
                    Color32::from_rgb(167, 139, 250)
                } else {
                    Color32::from_rgb(124, 58, 237)
                }
            }
            AccentColor::Slate => {
                if dark {
                    Color32::from_rgb(148, 163, 184)
                } else {
                    Color32::from_rgb(71, 85, 105)
                }
            }
        };
        let accent_soft = Color32::from_rgba_unmultiplied(
            accent.r(),
            accent.g(),
            accent.b(),
            if dark { 42 } else { 28 },
        );
        if dark {
            Self {
                accent,
                accent_soft,
                ok: Color32::from_rgb(52, 211, 153),
                warn: Color32::from_rgb(251, 191, 36),
                danger: Color32::from_rgb(248, 113, 113),
                muted: Color32::from_rgb(148, 163, 184),
                card_bg: Color32::from_rgb(24, 28, 38),
                card_stroke: Color32::from_rgb(44, 52, 68),
                sidebar_bg: Color32::from_rgb(17, 20, 28),
            }
        } else {
            Self {
                accent,
                accent_soft,
                ok: Color32::from_rgb(5, 150, 105),
                warn: Color32::from_rgb(217, 119, 6),
                danger: Color32::from_rgb(220, 38, 38),
                muted: Color32::from_rgb(100, 116, 139),
                card_bg: Color32::from_rgb(255, 255, 255),
                card_stroke: Color32::from_rgb(226, 232, 240),
                sidebar_bg: Color32::from_rgb(241, 245, 249),
            }
        }
    }
}

/// Comparable key representing the visual settings that require re-applying egui theme/style.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ThemeKey {
    pub theme: ThemeMode,
    pub accent: AccentColor,
    pub scale_bp: u32,
}

impl ThemeKey {
    pub fn from_prefs(prefs: &StudioPrefs) -> Self {
        let clamped = if prefs.font_scale.is_finite() {
            prefs.font_scale.clamp(0.85, 1.35)
        } else {
            1.05
        };
        Self {
            theme: prefs.theme,
            accent: prefs.accent,
            scale_bp: (clamped * 100.0).round() as u32,
        }
    }
}

pub fn apply_theme(ctx: &egui::Context, prefs: &StudioPrefs) -> Palette {
    let pal = Palette::for_prefs(prefs);
    let mut visuals = match prefs.theme {
        ThemeMode::Dark => Visuals::dark(),
        ThemeMode::Light => Visuals::light(),
    };
    if matches!(prefs.theme, ThemeMode::Dark) {
        visuals.panel_fill = Color32::from_rgb(15, 18, 25);
        visuals.window_fill = Color32::from_rgb(20, 24, 33);
        visuals.faint_bg_color = Color32::from_rgb(28, 33, 44);
        visuals.extreme_bg_color = Color32::from_rgb(11, 14, 20);
    } else {
        visuals.panel_fill = Color32::from_rgb(248, 250, 252);
        visuals.window_fill = Color32::from_rgb(255, 255, 255);
        visuals.faint_bg_color = Color32::from_rgb(241, 245, 249);
        visuals.extreme_bg_color = Color32::from_rgb(255, 255, 255);
    }
    visuals.selection.bg_fill = pal.accent_soft;
    visuals.selection.stroke = Stroke::new(1.2_f32, pal.accent);
    visuals.hyperlink_color = pal.accent;
    visuals.widgets.noninteractive.corner_radius = CornerRadius::same(8);
    visuals.widgets.inactive.corner_radius = CornerRadius::same(8);
    visuals.widgets.hovered.corner_radius = CornerRadius::same(8);
    visuals.widgets.active.corner_radius = CornerRadius::same(8);

    let egui_theme = match prefs.theme {
        ThemeMode::Dark => egui::Theme::Dark,
        ThemeMode::Light => egui::Theme::Light,
    };
    ctx.set_theme(egui_theme);
    ctx.set_visuals_of(egui_theme, visuals);
    let safe_scale = if prefs.font_scale.is_finite() {
        prefs.font_scale.clamp(0.85, 1.35)
    } else {
        1.05
    };
    // Use zoom_factor rather than set_pixels_per_point so OS HiDPI scaling is preserved.
    ctx.set_zoom_factor(safe_scale);

    ctx.style_mut_of(egui_theme, |style| {
        style.spacing.item_spacing = egui::vec2(10.0, 8.0);
        style.spacing.button_padding = egui::vec2(12.0, 6.0);
    });
    pal
}

pub fn card_frame(pal: &Palette) -> egui::Frame {
    egui::Frame::new()
        .fill(pal.card_bg)
        .stroke(Stroke::new(1.0_f32, pal.card_stroke))
        .corner_radius(CornerRadius::same(10))
        .inner_margin(Margin::same(14))
}

pub fn badge(ui: &mut Ui, text: &str, color: Color32) {
    let bg = Color32::from_rgba_unmultiplied(color.r(), color.g(), color.b(), 30);
    egui::Frame::new()
        .fill(bg)
        .stroke(Stroke::new(1.0_f32, color))
        .corner_radius(CornerRadius::same(12))
        .inner_margin(Margin::symmetric(10, 3))
        .show(ui, |ui| {
            ui.label(RichText::new(text).color(color).strong().size(12.0));
        });
}

pub fn kpi_card(ui: &mut Ui, pal: &Palette, title: &str, value: &str, sub: &str, color: Color32) {
    card_frame(pal).show(ui, |ui| {
        ui.set_width(ui.available_width());
        ui.set_min_height(78.0);
        ui.vertical(|ui| {
            ui.label(RichText::new(title).color(pal.muted).size(12.0));
            ui.add_space(4.0);
            ui.label(RichText::new(value).color(color).strong().size(18.0));
            ui.add_space(2.0);
            ui.add(egui::Label::new(RichText::new(sub).color(pal.muted).size(11.0)).wrap());
        });
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn theme_key_clamps_and_guards_non_finite_scale() {
        let mut p = StudioPrefs {
            font_scale: f32::NAN,
            ..Default::default()
        };
        assert_eq!(ThemeKey::from_prefs(&p).scale_bp, 105);
        p.font_scale = f32::INFINITY;
        assert_eq!(ThemeKey::from_prefs(&p).scale_bp, 105);
        p.font_scale = 5.0;
        assert_eq!(ThemeKey::from_prefs(&p).scale_bp, 135);
        p.font_scale = 0.1;
        assert_eq!(ThemeKey::from_prefs(&p).scale_bp, 85);
    }
}
