//! Maintenance hub: storage browser, doctor diagnostics, model catalog, and appearance settings.

use crate::backend::{
    AccentColor, BackendWorker, DashboardSnapshot, StudioPrefs, ThemeMode, WorkerCmd,
};
use crate::theme::{badge, card_frame, Palette};
use egui::{RichText, ScrollArea, TextEdit, Ui};
use qqbot_core::{fallback_models_studio_json, APP_VERSION, STUDIO_VERSION};
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use super::{truncate_chars, ViewState};

struct ModelCatalogRow {
    id: String,
    id_lower: String,
    label: String,
    label_lower: String,
    tier: String,
}

fn cached_model_catalog() -> &'static [ModelCatalogRow] {
    static CATALOG: OnceLock<Vec<ModelCatalogRow>> = OnceLock::new();
    CATALOG.get_or_init(|| {
        let mut rows = Vec::new();
        if let Some(arr) = fallback_models_studio_json().as_array() {
            for item in arr {
                let id = item
                    .get("id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string();
                let label = item
                    .get("label")
                    .and_then(|v| v.as_str())
                    .unwrap_or(&id)
                    .to_string();
                let tier = item
                    .get("tier")
                    .and_then(|v| v.as_str())
                    .or_else(|| item.get("tag").and_then(|v| v.as_str()))
                    .unwrap_or("-")
                    .to_string();
                rows.push(ModelCatalogRow {
                    id_lower: id.to_ascii_lowercase(),
                    label_lower: label.to_ascii_lowercase(),
                    id,
                    label,
                    tier,
                });
            }
        }
        rows
    })
}


pub fn render_storage(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ui.horizontal(|ui| {
        ui.heading("数据与记忆库 (SQLite WAL)");
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
            if ui.button("刷新库状态").clicked() {
                worker.send(WorkerCmd::Refresh);
            }
        });
    });
    ui.add_space(6.0);

    for db in &snap.databases {
        card_frame(pal).show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new(&db.name).strong().size(14.5));
                if !db.exists {
                    badge(ui, "未创建", pal.muted);
                } else if db.integrity_ok {
                    badge(ui, &format!("正常 · {}", db.journal_mode), pal.ok);
                } else {
                    badge(ui, "异常", pal.danger);
                }
                ui.label(
                    RichText::new(format!(
                        "主库 {:.1} KB · WAL {:.1} KB",
                        db.size_bytes as f64 / 1024.0,
                        db.wal_bytes as f64 / 1024.0
                    ))
                    .color(pal.muted)
                    .size(12.0),
                );
            });
            ui.label(RichText::new(&db.path).monospace().color(pal.muted).size(11.5));
            if let Some(err) = &db.error {
                ui.label(RichText::new(err).color(pal.danger));
            }
            if !db.tables.is_empty() {
                ui.add_space(4.0);
                ui.horizontal_wrapped(|ui| {
                    for (tbl, count) in &db.tables {
                        let active = state.selected_db_path.as_deref() == Some(Path::new(&db.path))
                            && state.selected_table == *tbl;
                        let label = format!("{tbl} ({count})");
                        if ui.selectable_label(active, label).clicked() {
                            let db_path = PathBuf::from(&db.path);
                            state.selected_db_path = Some(db_path.clone());
                            state.selected_table = tbl.clone();
                            state.table_error = None;
                            worker.send(WorkerCmd::LoadTablePreview {
                                db_path,
                                table: tbl.clone(),
                                limit: 50,
                            });
                        }
                    }
                });
            }
        });
        ui.add_space(8.0);
    }

    if let Some(err) = &state.table_error {
        ui.label(RichText::new(err).color(pal.danger));
    }

    if let Some(preview) = &state.table_preview {
        card_frame(pal).show(ui, |ui| {
            ui.label(
                RichText::new(format!(
                    "表预览: {}（最近 {} 条）",
                    preview.table,
                    preview.rows.len()
                ))
                .strong(),
            );
            ui.label(
                RichText::new(&preview.db_path)
                    .monospace()
                    .color(pal.muted)
                    .size(11.0),
            );
            ui.separator();
            if preview.rows.is_empty() {
                ui.label(RichText::new("该表当前无记录。").color(pal.muted));
            } else {
                ScrollArea::both()
                    .id_salt("table_preview_scroll")
                    .max_height(320.0)
                    .show(ui, |ui| {
                        for (idx, row) in preview.rows.iter().enumerate() {
                            let line = serde_json::to_string(row).unwrap_or_default();
                            let clipped = truncate_chars(&line, 360);
                            ui.label(
                                RichText::new(format!("#{:02}  {clipped}", idx + 1))
                                    .monospace()
                                    .size(12.0),
                            );
                        }
                    });
            }
        });
    }
}


pub fn render_doctor(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ui.horizontal(|ui| {
        ui.heading("系统诊断、空间卫生与模型目录");
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
            if ui.button("重新体检").clicked() {
                worker.send(WorkerCmd::Refresh);
            }
        });
    });
    ui.add_space(6.0);

    card_frame(pal).show(ui, |ui| {
        ui.horizontal_wrapped(|ui| {
            ui.label(RichText::new("发行包与磁盘卫生 (Hygiene)").strong().size(15.0));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui
                    .add(egui::Button::new(
                        RichText::new("执行清理可回收包").color(pal.warn),
                    ))
                    .clicked()
                {
                    worker.send(WorkerCmd::PruneReleases { apply: true });
                }
                if ui.button("模拟清理 (Dry-Run)").clicked() {
                    worker.send(WorkerCmd::PruneReleases { apply: false });
                }
            });
        });
        ui.separator();
        ui.label(format!(
            "当前活跃运行时: {} · 历史包总占用: {:.2} MB · 可回收: {:.2} MB · 构建产物: {:.2} MB · 日志: {:.2} MB",
            if snap.hygiene.active_runtime_target.is_empty() {
                "(源码 / 原生 Rust)"
            } else {
                &snap.hygiene.active_runtime_target
            },
            snap.hygiene.total_releases_mb,
            snap.hygiene.reclaimable_release_mb,
            snap.hygiene.build_artifacts_mb,
            snap.hygiene.logs_mb,
        ));
        if !snap.hygiene.releases.is_empty() {
            ui.add_space(6.0);
            for rel in &snap.hygiene.releases {
                ui.horizontal_wrapped(|ui| {
                    let (tag, col) = if rel.active {
                        ("活跃", pal.ok)
                    } else if rel.protected_backup {
                        ("保护备份", pal.accent)
                    } else if rel.prunable {
                        ("可清理", pal.warn)
                    } else {
                        ("保留", pal.muted)
                    };
                    badge(ui, tag, col);
                    ui.label(RichText::new(&rel.name).monospace());
                    ui.label(
                        RichText::new(format!("{:.2} MB", rel.size_mb))
                            .color(pal.muted)
                            .size(12.0),
                    );
                });
            }
        }
        if let Some(pr) = &state.last_prune {
            ui.add_space(6.0);
            ui.label(
                RichText::new(format!(
                    "最近清理报告 ({}): 候选 {} · 已删 {} · 失败 {} · 释放 {:.2} MB",
                    if pr.applied { "已执行" } else { "预演" },
                    pr.candidates.len(),
                    pr.removed.len(),
                    pr.failed.len(),
                    pr.bytes_reclaimed as f64 / (1024.0 * 1024.0)
                ))
                .color(pal.accent)
                .size(12.0),
            );
        }
    });

    ui.add_space(10.0);

    // Built-in model catalog
    card_frame(pal).show(ui, |ui| {
        ui.horizontal(|ui| {
            ui.label(RichText::new("内置模型目录 (qqbot-core)").strong().size(15.0));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                ui.add(
                    TextEdit::singleline(&mut state.model_search)
                        .desired_width(200.0)
                        .hint_text("筛选模型 ID / 名称..."),
                );
            });
        });
        ui.separator();
        let kw = state.model_search.trim().to_ascii_lowercase();
        let catalog = cached_model_catalog();
        ScrollArea::vertical()
            .id_salt("model_catalog_scroll")
            .max_height(260.0)
            .show(ui, |ui| {
                egui::Grid::new("model_catalog_grid")
                    .num_columns(3)
                    .striped(true)
                    .spacing([16.0, 5.0])
                    .show(ui, |ui| {
                        ui.label(RichText::new("模型 ID").strong());
                        ui.label(RichText::new("显示名称").strong());
                        ui.label(RichText::new("标签 / 能力").strong());
                        ui.end_row();
                        for row in catalog {
                            if !kw.is_empty()
                                && !row.id_lower.contains(&kw)
                                && !row.label_lower.contains(&kw)
                            {
                                continue;
                            }
                            ui.label(RichText::new(&row.id).monospace().size(12.0));
                            ui.label(&row.label);
                            ui.label(RichText::new(&row.tier).color(pal.muted).size(12.0));
                            ui.end_row();
                        }
                    });
            });
    });
}

pub fn render_settings(
    ui: &mut Ui,
    pal: &Palette,
    prefs: &mut StudioPrefs,
    worker: &BackendWorker,
    home: &Path,
    cjk_font: Option<&Path>,
) {
    ui.heading("外观设置与关于");
    ui.add_space(6.0);

    card_frame(pal).show(ui, |ui| {
        ui.label(RichText::new("Studio 外观偏好").strong().size(15.0));
        ui.separator();

        ui.horizontal(|ui| {
            ui.label("主题模式:");
            ui.selectable_value(&mut prefs.theme, ThemeMode::Dark, "深色 (Dark)");
            ui.selectable_value(&mut prefs.theme, ThemeMode::Light, "浅色 (Light)");
        });

        ui.horizontal(|ui| {
            ui.label("强调色:");
            ui.selectable_value(&mut prefs.accent, AccentColor::Blue, "钴蓝");
            ui.selectable_value(&mut prefs.accent, AccentColor::Green, "翠绿");
            ui.selectable_value(&mut prefs.accent, AccentColor::Violet, "星紫");
            ui.selectable_value(&mut prefs.accent, AccentColor::Slate, "岩灰");
        });

        ui.horizontal(|ui| {
            ui.label("界面缩放:");
            ui.add(egui::Slider::new(&mut prefs.font_scale, 0.85..=1.35).step_by(0.05));
        });

        ui.horizontal(|ui| {
            ui.label("后台自动刷新 (秒):");
            ui.add(egui::Slider::new(&mut prefs.auto_refresh_secs, 2..=60));
        });

        ui.add_space(8.0);
        if ui
            .add(egui::Button::new(RichText::new("保存偏好设置").color(pal.ok)))
            .clicked()
        {
            worker.send(WorkerCmd::SavePrefs(prefs.clone()));
        }
    });

    ui.add_space(10.0);

    card_frame(pal).show(ui, |ui| {
        ui.label(RichText::new("关于 QQBot Studio").strong().size(15.0));
        ui.separator();
        ui.label(format!(
            "QQBot Studio v{STUDIO_VERSION} (Core v{APP_VERSION})"
        ));
        ui.label(
            RichText::new("纯原生 Rust 桌面端 (eframe + egui + OpenGL/glow)，已彻底移除旧版 pywebview / HTML-JS SPA / Python Studio RPC Sidecar。")
                .color(pal.muted),
        );
        ui.add_space(4.0);
        ui.label(
            RichText::new(format!("工作目录: {}", home.display()))
                .monospace()
                .size(12.0),
        );
        ui.label(
            RichText::new(format!(
                "中文字体: {}",
                cjk_font
                    .map(|p| p.display().to_string())
                    .unwrap_or_else(|| "内置默认字体".to_string())
            ))
            .monospace()
            .size(12.0),
        );
    });
}

