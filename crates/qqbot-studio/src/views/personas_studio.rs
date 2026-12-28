//! Interactive visual Persona Workshop (browse, search, create, edit, duplicate, switch, delete).

use crate::backend::{BackendWorker, DashboardSnapshot, WorkerCmd};
use crate::theme::{badge, card_frame, Palette};
use egui::{RichText, ScrollArea, TextEdit, Ui};
use qqbot_core::personas::PersonaEdit;

use super::{NavPage, ViewState, YamlSubTab};

#[derive(Debug, Clone, Default)]
pub struct PersonaEditorState {
    pub creating_new: bool,
    pub original_name: Option<String>,
    pub name: String,
    pub description: String,
    pub greeting: String,
    pub tags_csv: String,
    pub prompt: String,
    pub search: String,
    pub confirm_delete: Option<String>,
}

impl PersonaEditorState {
    pub fn load_from_detail(&mut self, p: &qqbot_core::personas::PersonaDetail) {
        self.creating_new = false;
        self.original_name = Some(p.name.clone());
        self.name = p.name.clone();
        self.description = p.description.clone();
        self.greeting = p.greeting.clone();
        self.tags_csv = p.tags.join(", ");
        self.prompt = p.prompt.clone();
        self.confirm_delete = None;
    }

    pub fn start_new(&mut self) {
        self.creating_new = true;
        self.original_name = None;
        self.name.clear();
        self.description.clear();
        self.greeting.clear();
        self.tags_csv.clear();
        self.prompt.clear();
        self.confirm_delete = None;
    }

    pub fn duplicate_current(&mut self) {
        let base = if self.name.trim().is_empty() {
            "新人设"
        } else {
            self.name.trim()
        };
        self.creating_new = true;
        self.original_name = None;
        self.name = format!("{base} 副本");
        self.confirm_delete = None;
    }

    pub fn to_edit(&self, set_active: bool) -> PersonaEdit {
        let tags = self
            .tags_csv
            .split([',', '，', '、'])
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect();
        PersonaEdit {
            name: self.name.trim().to_string(),
            description: self.description.trim().to_string(),
            greeting: self.greeting.trim().to_string(),
            prompt: self.prompt.clone(),
            tags,
            set_active,
        }
    }
}

pub fn render_personas_studio(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    // Auto-select the active persona on first visit.
    if !state.persona_editor.creating_new && state.persona_editor.original_name.is_none() {
        if let Some(active) = snap
            .personas_detailed
            .presets
            .iter()
            .find(|p| p.active)
            .or_else(|| snap.personas_detailed.presets.first())
        {
            state.persona_editor.load_from_detail(active);
        }
    }

    ui.horizontal_wrapped(|ui| {
        ui.heading("人设工坊");
        let active_label = if snap.personas.active.is_empty() {
            "未设置"
        } else {
            &snap.personas.active
        };
        badge(ui, &format!("当前生效：{active_label}"), pal.ok);
        ui.add_space(8.0);
        if ui.button("+ 新建人设").clicked() {
            state.persona_editor.start_new();
        }
        if ui.button("切至高级 YAML").clicked() {
            state.page = NavPage::AdvancedYaml;
            state.yaml_subtab = YamlSubTab::PersonasYaml;
            if !state.personas_loaded {
                state.personas_loaded = true;
                worker.send(WorkerCmd::LoadPersonasText);
            }
        }
    });
    ui.add_space(8.0);

    ui.columns(2, |cols| {
        // Left: searchable persona list
        card_frame(pal).show(&mut cols[0], |ui| {
            ui.horizontal(|ui| {
                ui.label(
                    RichText::new(format!(
                        "全部预设 ({})",
                        snap.personas_detailed.presets.len()
                    ))
                    .strong(),
                );
                ui.add_space(6.0);
                ui.add(
                    TextEdit::singleline(&mut state.persona_editor.search)
                        .desired_width(f32::INFINITY)
                        .hint_text("搜索名称或标签..."),
                );
            });
            ui.separator();
            let kw = state.persona_editor.search.trim().to_ascii_lowercase();
            ScrollArea::vertical()
                .id_salt("persona_studio_list")
                .max_height(560.0)
                .show(ui, |ui| {
                    for p in &snap.personas_detailed.presets {
                        let hay = format!(
                            "{} {} {}",
                            p.name,
                            p.description,
                            p.tags.join(" ")
                        )
                        .to_ascii_lowercase();
                        if !kw.is_empty() && !hay.contains(&kw) {
                            continue;
                        }
                        let selected = !state.persona_editor.creating_new
                            && state.persona_editor.original_name.as_deref()
                                == Some(p.name.as_str());
                        let frame_bg = if selected {
                            pal.accent_soft
                        } else {
                            pal.sidebar_bg
                        };
                        egui::Frame::new()
                            .fill(frame_bg)
                            .stroke(egui::Stroke::new(
                                if selected { 1.4_f32 } else { 0.8_f32 },
                                if selected { pal.accent } else { pal.card_stroke },
                            ))
                            .corner_radius(egui::CornerRadius::same(8))
                            .inner_margin(egui::Margin::same(10))
                            .show(ui, |ui| {
                                ui.set_width(ui.available_width());
                                ui.horizontal_wrapped(|ui| {
                                    ui.label(RichText::new(&p.name).strong().size(13.5));
                                    if p.active {
                                        badge(ui, "生效中", pal.ok);
                                    }
                                    ui.label(
                                        RichText::new(format!("{} 字", p.prompt.chars().count()))
                                            .color(pal.muted)
                                            .size(11.0),
                                    );
                                });
                                if !p.description.is_empty() {
                                    ui.label(
                                        RichText::new(&p.description)
                                            .color(pal.muted)
                                            .size(11.5),
                                    );
                                }
                                if !p.tags.is_empty() {
                                    ui.label(
                                        RichText::new(p.tags.join(" · "))
                                            .color(pal.accent)
                                            .size(11.0),
                                    );
                                }
                                ui.add_space(4.0);
                                ui.horizontal_wrapped(|ui| {
                                    if ui.small_button("编辑").clicked() {
                                        state.persona_editor.load_from_detail(p);
                                    }
                                    if !p.active && ui.small_button("设为当前").clicked() {
                                        worker.send(WorkerCmd::SwitchPersona(p.name.clone()));
                                    }
                                });
                            });
                        ui.add_space(6.0);
                    }
                });
        });

        // Right: visual editor form
        card_frame(pal).show(&mut cols[1], |ui| {
            let is_new = state.persona_editor.creating_new;
            let orig_name = state.persona_editor.original_name.clone();
            let is_active = orig_name
                .as_deref()
                .map(|n| n == snap.personas.active)
                .unwrap_or(false);

            ui.horizontal_wrapped(|ui| {
                ui.label(
                    RichText::new(if is_new {
                        "创建新人设"
                    } else {
                        "编辑人设预设"
                    })
                    .strong()
                    .size(15.0),
                );
                if is_active {
                    badge(ui, "当前生效", pal.ok);
                }
            });
            ui.separator();

            egui::Grid::new("persona_edit_grid")
                .num_columns(2)
                .spacing([12.0, 8.0])
                .show(ui, |ui| {
                    ui.label(RichText::new("人设名称").strong());
                    ui.add(
                        TextEdit::singleline(&mut state.persona_editor.name)
                            .desired_width(f32::INFINITY)
                            .hint_text("例如：雪村樱吹雪"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("简介描述").strong());
                    ui.add(
                        TextEdit::singleline(&mut state.persona_editor.description)
                            .desired_width(f32::INFINITY)
                            .hint_text("一句话介绍角色性格与特点"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("开场白").strong());
                    ui.add(
                        TextEdit::singleline(&mut state.persona_editor.greeting)
                            .desired_width(f32::INFINITY)
                            .hint_text("可留空"),
                    );
                    ui.end_row();

                    ui.label(RichText::new("标签").strong());
                    ui.add(
                        TextEdit::singleline(&mut state.persona_editor.tags_csv)
                            .desired_width(f32::INFINITY)
                            .hint_text("使用逗号分隔，如：温柔, 猫娘, 甜点"),
                    );
                    ui.end_row();
                });

            ui.add_space(8.0);
            ui.horizontal(|ui| {
                ui.label(RichText::new("系统提示词 (prompt)").strong());
                ui.label(
                    RichText::new(format!(
                        "{} 字",
                        state.persona_editor.prompt.chars().count()
                    ))
                    .color(pal.muted)
                    .size(11.5),
                );
            });
            ScrollArea::vertical()
                .id_salt("persona_prompt_editor_scroll")
                .max_height(320.0)
                .show(ui, |ui| {
                    ui.add(
                        TextEdit::multiline(&mut state.persona_editor.prompt)
                            .desired_width(f32::INFINITY)
                            .desired_rows(14)
                            .hint_text("输入完整角色设定、口癖与互动原则..."),
                    );
                });

            ui.add_space(10.0);
            ui.horizontal_wrapped(|ui| {
                let save_lbl = if is_new { "创建人设" } else { "保存修改" };
                if ui
                    .button(RichText::new(save_lbl).color(pal.ok).strong())
                    .clicked()
                {
                    let edit = state.persona_editor.to_edit(false);
                    worker.send(WorkerCmd::UpsertPersona {
                        original_name: orig_name.clone(),
                        edit,
                    });
                    if is_new {
                        state.persona_editor.creating_new = false;
                        state.persona_editor.original_name =
                            Some(state.persona_editor.name.trim().to_string());
                    } else {
                        state.persona_editor.original_name =
                            Some(state.persona_editor.name.trim().to_string());
                    }
                }
                if !is_active && !is_new {
                    if let Some(name) = orig_name.clone() {
                        if ui.button("设为当前生效").clicked() {
                            worker.send(WorkerCmd::SwitchPersona(name));
                        }
                    }
                }
                if !is_new && ui.button("复制为新人设").clicked() {
                    state.persona_editor.duplicate_current();
                }
                if !is_new && !is_active {
                    if let Some(name) = orig_name.clone() {
                        let confirming = state.persona_editor.confirm_delete.as_deref()
                            == Some(name.as_str());
                        if confirming {
                            if ui
                                .button(RichText::new("确认删除").color(pal.danger).strong())
                                .clicked()
                            {
                                worker.send(WorkerCmd::DeletePersona(name));
                                state.persona_editor.start_new();
                            }
                            if ui.button("取消").clicked() {
                                state.persona_editor.confirm_delete = None;
                            }
                        } else if ui
                            .button(RichText::new("删除人设").color(pal.danger))
                            .clicked()
                        {
                            state.persona_editor.confirm_delete = Some(name);
                        }
                    }
                }
            });
            ui.add_space(4.0);
            ui.label(
                RichText::new("保存时会保留 id / avatar / gemini_gem_url 等扩展字段，并自动更新 personas.yaml.bak 备份。")
                    .color(pal.muted)
                    .size(11.0),
            );
        });
    });
}
