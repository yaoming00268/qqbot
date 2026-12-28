//! Real-time log viewer with cached severity/search filtering and auto-follow.

use crate::backend::{BackendWorker, DashboardSnapshot, WorkerCmd};
use crate::theme::{badge, card_frame, Palette};
use egui::{Color32, RichText, ScrollArea, TextEdit, Ui};

use super::{hash_text, truncate_chars, ViewState};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LogSeverity {
    Error,
    Warn,
    Normal,
}

#[derive(Debug, Clone)]
pub struct CachedLogLine {
    pub text: String,
    pub severity: LogSeverity,
}

pub fn filter_log_lines(content: &str, level: &str, search: &str) -> (usize, Vec<CachedLogLine>) {
    let kw = search.trim().to_ascii_lowercase();
    let mut total = 0usize;
    let mut out = Vec::new();
    for line in content.lines() {
        total += 1;
        let upper = line.to_ascii_uppercase();
        let is_err = upper.contains("ERROR")
            || upper.contains("CRITICAL")
            || upper.contains("FATAL")
            || upper.contains("TRACEBACK");
        let is_warn = upper.contains("WARN");
        if level == "ERROR" && !is_err {
            continue;
        }
        if level == "WARN" && !is_warn {
            continue;
        }
        if level == "INFO" && !upper.contains("INFO") {
            continue;
        }
        if !kw.is_empty() && !line.to_ascii_lowercase().contains(&kw) {
            continue;
        }
        let severity = if is_err {
            LogSeverity::Error
        } else if is_warn {
            LogSeverity::Warn
        } else {
            LogSeverity::Normal
        };
        out.push(CachedLogLine {
            text: line.to_string(),
            severity,
        });
    }
    (total, out)
}


pub fn render_logs(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ui.horizontal(|ui| {
        ui.heading("实时日志与崩溃诊断");
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
            if ui.button("刷新当前日志").clicked() {
                worker.send(WorkerCmd::LoadLogTail {
                    filename: state.selected_log.clone(),
                    max_bytes: 96 * 1024,
                });
            }
        });
    });
    ui.add_space(6.0);

    // Fault summary strip
    card_frame(pal).show(ui, |ui| {
        ui.horizontal_wrapped(|ui| {
            badge(
                ui,
                &format!("访问违规/崩溃: {}", snap.faults.access_violations),
                if snap.faults.access_violations > 0 {
                    pal.danger
                } else {
                    pal.ok
                },
            );
            badge(
                ui,
                &format!("运行错误: {}", snap.faults.runtime_error_count),
                if snap.faults.runtime_error_count > 0 {
                    pal.warn
                } else {
                    pal.ok
                },
            );
            badge(
                ui,
                &format!("运行警告: {}", snap.faults.runtime_warning_count),
                pal.muted,
            );
            badge(
                ui,
                &format!("Crash 记录: {}", snap.faults.crash_entries),
                if snap.faults.crash_entries > 0 {
                    pal.danger
                } else {
                    pal.muted
                },
            );
        });
        if !snap.faults.top_signatures.is_empty() {
            ui.add_space(6.0);
            ui.label(RichText::new("高频错误签名:").color(pal.muted).size(12.0));
            for sig in snap.faults.top_signatures.iter().take(4) {
                ui.label(
                    RichText::new(format!("  ×{}  {}", sig.count, truncate_chars(&sig.sample, 160)))
                        .monospace()
                        .size(11.5),
                );
            }
        }
    });

    ui.add_space(8.0);

    // Filter controls
    ui.horizontal_wrapped(|ui| {
        ui.label("文件:");
        egui::ComboBox::from_id_salt("log_file_combo")
            .selected_text(&state.selected_log)
            .show_ui(ui, |ui| {
                if snap.log_files.is_empty() {
                    ui.selectable_value(
                        &mut state.selected_log,
                        "core_runtime.log".to_string(),
                        "core_runtime.log",
                    );
                } else {
                    for f in &snap.log_files {
                        if ui
                            .selectable_value(&mut state.selected_log, f.clone(), f)
                            .clicked()
                        {
                            worker.send(WorkerCmd::LoadLogTail {
                                filename: f.clone(),
                                max_bytes: 96 * 1024,
                            });
                        }
                    }
                }
            });

        ui.label("级别:");
        for lvl in ["ALL", "ERROR", "WARN", "INFO"] {
            ui.selectable_value(&mut state.log_filter_level, lvl.to_string(), lvl);
        }

        ui.label("搜索:");
        ui.add(
            TextEdit::singleline(&mut state.log_search)
                .desired_width(180.0)
                .hint_text("关键字过滤..."),
        );

        ui.checkbox(&mut state.log_auto_follow, "自动跟随");
    });

    ui.add_space(6.0);

    card_frame(pal).show(ui, |ui| {
        let cache_key = (
            hash_text(&state.log_content),
            state.log_filter_level.clone(),
            state.log_search.clone(),
        );
        if cache_key != state.log_cache_key {
            let (total, filtered) = filter_log_lines(
                &state.log_content,
                &state.log_filter_level,
                &state.log_search,
            );
            state.log_total_lines = total;
            state.log_filtered_lines = filtered;
            state.log_cache_key = cache_key;
        }

        ui.horizontal(|ui| {
            ui.label(
                RichText::new(format!(
                    "显示 {} / {} 行 ({})",
                    state.log_filtered_lines.len(),
                    state.log_total_lines,
                    state.selected_log
                ))
                .color(pal.muted)
                .size(11.5),
            );
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if !state.log_filtered_lines.is_empty() && ui.small_button("复制筛选日志").clicked() {
                    let joined: String = state
                        .log_filtered_lines
                        .iter()
                        .map(|l| l.text.as_str())
                        .collect::<Vec<_>>()
                        .join("\n");
                    ui.ctx().copy_text(joined);
                    state.pending_toast = Some((
                        true,
                        format!("已复制 {} 行筛选日志到剪贴板。", state.log_filtered_lines.len()),
                    ));
                }
            });
        });
        ui.separator();

        ScrollArea::both()
            .id_salt("log_tail_scroll")
            .max_height(430.0)
            .stick_to_bottom(state.log_auto_follow)
            .show(ui, |ui| {
                if state.log_content.is_empty() {
                    ui.label(
                        RichText::new("点击「刷新当前日志」或选择日志文件查看尾部输出。")
                            .color(pal.muted),
                    );
                    return;
                }
                if state.log_filtered_lines.is_empty() {
                    ui.label(RichText::new("当前筛选条件下无匹配日志行。").color(pal.muted));
                    return;
                }
                for entry in &state.log_filtered_lines {
                    let color = match entry.severity {
                        LogSeverity::Error => pal.danger,
                        LogSeverity::Warn => pal.warn,
                        LogSeverity::Normal => Color32::PLACEHOLDER,
                    };
                    let mut rt = RichText::new(&entry.text).monospace().size(12.0);
                    if color != Color32::PLACEHOLDER {
                        rt = rt.color(color);
                    }
                    ui.label(rt);
                }
            });
    });
}

