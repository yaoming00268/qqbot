//! Advanced raw YAML editor with section outline navigation (fallback for power users).

use crate::backend::{BackendWorker, DashboardSnapshot, WorkerCmd};
use crate::theme::{badge, card_frame, Palette};
use egui::{RichText, ScrollArea, TextEdit, Ui};
use qqbot_core::config::parse_config_yaml;
use qqbot_core::yaml_edit::{list_top_level_sections, top_level_section_range};
use std::path::Path;

use super::{hash_text, NavPage, ViewState, YamlSubTab};

fn section_title_cn(key: &str) -> &'static str {
    match key {
        "model_backend" => "模型后端",
        "model_routing" => "模型路由",
        "webchat" => "网页会话",
        "deepseek_harness" => "DeepSeek SDK",
        "agy_cli" => "Agy CLI",
        "openai_compatible" => "OpenAI 兼容",
        "gemini_web_worker" => "Gemini Web MCP",
        "agent" => "自主智能体",
        "qq" => "官方 QQ Bot",
        "antigravity" => "Antigravity LS",
        "bot" => "基础机器人",
        "humanization" => "拟人化表达",
        "memory_v2" => "混合记忆 v2",
        "group_ops" => "群管理",
        "plugins" => "插件系统",
        "onebot" => "OneBot 网关",
        "media" => "媒体与文件",
        "stickers" => "表情包",
        "sandbox" => "活动沙箱",
        "emotion" => "情感分析",
        "voice" => "语音合成",
        "broadcast_voice" => "直播语音",
        "video_voice" => "视频语音",
        "vtuber" => "VTuber 覆盖层",
        "bilibili" => "B站直播",
        _ => "扩展段",
    }
}

pub fn render_advanced_yaml_hub(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
    home: &Path,
) {
    ui.horizontal_wrapped(|ui| {
        ui.heading("高级 YAML 编辑器");
        ui.add_space(10.0);
        if ui
            .selectable_label(state.yaml_subtab == YamlSubTab::ConfigYaml, "config.yaml")
            .clicked()
        {
            state.yaml_subtab = YamlSubTab::ConfigYaml;
            if !state.config_loaded {
                state.config_loaded = true;
                worker.send(WorkerCmd::LoadConfigText);
            }
        }
        if ui
            .selectable_label(
                state.yaml_subtab == YamlSubTab::PersonasYaml,
                "personas.yaml",
            )
            .clicked()
        {
            state.yaml_subtab = YamlSubTab::PersonasYaml;
            if !state.personas_loaded {
                state.personas_loaded = true;
                worker.send(WorkerCmd::LoadPersonasText);
            }
        }
        ui.add_space(10.0);
        if ui.small_button("返回可视化配置").clicked() {
            state.page = if state.yaml_subtab == YamlSubTab::PersonasYaml {
                NavPage::Personas
            } else {
                NavPage::ConfigCore
            };
        }
    });
    ui.add_space(6.0);
    match state.yaml_subtab {
        YamlSubTab::ConfigYaml => render_config(ui, pal, snap, worker, state, home),
        YamlSubTab::PersonasYaml => render_personas(ui, pal, snap, worker, state),
    }
}

pub fn render_config(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
    home: &Path,
) {
    if !state.config_loaded {
        state.config_loaded = true;
        worker.send(WorkerCmd::LoadConfigText);
    }

    let dirty = state.config_dirty();
    let has_bak = snap.config_has_backup;

    ui.horizontal_wrapped(|ui| {
        ui.label(RichText::new("config.yaml").strong().size(15.0));
        if dirty {
            badge(ui, "未保存更改", pal.warn);
        }
        ui.add_space(8.0);
        if ui
            .add(egui::Button::new(RichText::new("保存配置").color(pal.ok).strong()))
            .clicked()
        {
            worker.send(WorkerCmd::SaveConfig(state.config_text.clone()));
        }
        if dirty && ui.button("放弃修改").clicked() {
            state.config_text = state.config_saved_text.clone();
            state.config_draft_hash = 0;
        }
        if has_bak && ui.button("从 .bak 恢复").clicked() {
            worker.send(WorkerCmd::RestoreConfigBackup);
        }
        if ui.button("重新加载").clicked() {
            worker.send(WorkerCmd::LoadConfigText);
        }
    });
    ui.add_space(6.0);

    // Cached live validation preview of draft text
    if state.config_content_ready {
        let cur_hash = hash_text(&state.config_text);
        if cur_hash != state.config_draft_hash {
            state.config_draft_hash = cur_hash;
            let draft_snap = parse_config_yaml(&state.config_text);
            state.config_draft_issues = draft_snap.health_issues(home);
        }
    }
    if state.config_content_ready && !state.config_draft_issues.is_empty() {
        card_frame(pal).show(ui, |ui| {
            ui.label(
                RichText::new(format!(
                    "实时草稿校验提示 ({} 项)",
                    state.config_draft_issues.len()
                ))
                .color(pal.warn)
                .strong(),
            );
            for issue in state.config_draft_issues.iter().take(4) {
                ui.label(
                    RichText::new(format!("[{}] {} — {}", issue.severity, issue.code, issue.message))
                        .size(12.0),
                );
            }
        });
        ui.add_space(6.0);
    }

    let sections = list_top_level_sections(&state.config_text);
    ui.horizontal(|ui| {
        // Left section outline navigator
        ui.vertical(|ui| {
            ui.set_width(196.0);
            card_frame(pal).show(ui, |ui| {
                ui.label(RichText::new("配置段大纲").strong().size(13.0));
                ui.separator();
                ScrollArea::vertical()
                    .id_salt("cfg_outline_scroll")
                    .max_height(460.0)
                    .show(ui, |ui| {
                        let all_selected = state.selected_yaml_section.is_none();
                        if ui
                            .selectable_label(all_selected, format!("全部 ({} 行)", state.config_text.lines().count()))
                            .clicked()
                        {
                            state.selected_yaml_section = None;
                        }
                        for (sec, line_no) in &sections {
                            let is_sel =
                                state.selected_yaml_section.as_deref() == Some(sec.as_str());
                            let cn = section_title_cn(sec);
                            if ui
                                .selectable_label(is_sel, format!("{cn} ({sec}:{line_no})"))
                                .clicked()
                            {
                                state.selected_yaml_section = Some(sec.clone());
                            }
                        }
                    });
            });
        });

        ui.add_space(8.0);

        // Right YAML editor or focused section preview
        card_frame(pal).show(ui, |ui| {
            ui.set_width(ui.available_width());
            if let Some(sec_name) = state.selected_yaml_section.clone() {
                if let Some((start, end)) =
                    top_level_section_range(&state.config_text, &sec_name)
                {
                    ui.horizontal_wrapped(|ui| {
                        badge(
                            ui,
                            &format!("大纲定位: {sec_name} (第 {start}–{end} 行)"),
                            pal.accent,
                        );
                        if ui.small_button("显示全文编辑").clicked() {
                            state.selected_yaml_section = None;
                        }
                    });
                    ui.add_space(4.0);
                    let snippet: String = state
                        .config_text
                        .lines()
                        .enumerate()
                        .filter(|(i, _)| i + 1 >= start && *i < end)
                        .map(|(i, l)| format!("{:>4} | {l}", i + 1))
                        .collect::<Vec<_>>()
                        .join("\n");
                    ScrollArea::vertical()
                        .id_salt("cfg_section_preview_scroll")
                        .max_height(460.0)
                        .show(ui, |ui| {
                            ui.label(RichText::new(snippet).monospace().size(12.0));
                        });
                    return;
                }
            }
            ui.label(
                RichText::new("完整 YAML 编辑（保存前自动生成 config.yaml.bak；常用参数推荐使用左侧可视化配置页）")
                    .color(pal.muted)
                    .size(11.5),
            );
            ui.add_space(4.0);
            ScrollArea::vertical()
                .id_salt("cfg_yaml_editor_scroll")
                .max_height(460.0)
                .show(ui, |ui| {
                    ui.add(
                        TextEdit::multiline(&mut state.config_text)
                            .font(egui::TextStyle::Monospace)
                            .desired_width(f32::INFINITY)
                            .desired_rows(26),
                    );
                });
        });
    });
}

pub fn render_personas(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    if !state.personas_loaded {
        state.personas_loaded = true;
        worker.send(WorkerCmd::LoadPersonasText);
    }

    let dirty = state.personas_dirty();
    let has_bak = snap.personas_has_backup;

    ui.horizontal_wrapped(|ui| {
        ui.label(RichText::new("personas.yaml").strong().size(15.0));
        if dirty {
            badge(ui, "未保存更改", pal.warn);
        }
        ui.add_space(8.0);
        if ui
            .add(egui::Button::new(RichText::new("保存人设").color(pal.ok).strong()))
            .clicked()
        {
            worker.send(WorkerCmd::SavePersonas(state.personas_text.clone()));
        }
        if dirty && ui.button("放弃修改").clicked() {
            state.personas_text = state.personas_saved_text.clone();
        }
        if has_bak && ui.button("从 .bak 恢复").clicked() {
            worker.send(WorkerCmd::RestorePersonasBackup);
        }
        if ui.button("重新加载").clicked() {
            worker.send(WorkerCmd::LoadPersonasText);
        }
    });
    ui.add_space(6.0);

    card_frame(pal).show(ui, |ui| {
        let lines = state.personas_text.lines().count();
        ui.label(
            RichText::new(format!(
                "共 {lines} 行 · 原子写入并保留 personas.yaml.bak 备份"
            ))
            .color(pal.muted)
            .size(12.0),
        );
        ui.add_space(4.0);
        ScrollArea::vertical()
            .id_salt("personas_editor_scroll")
            .max_height(560.0)
            .show(ui, |ui| {
                ui.add(
                    TextEdit::multiline(&mut state.personas_text)
                        .font(egui::TextStyle::Monospace)
                        .desired_width(f32::INFINITY)
                        .desired_rows(30),
                );
            });
    });
}
