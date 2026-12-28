//! `qqbot_studio` — Pure Native Rust Desktop GUI for QQBot Studio v6.
//!
//! Built directly on `eframe` + `egui` + `qqbot-core`:
//! - Zero `pywebview` / `pythonnet` / WinForms / WebView2 / HTML-JS SPA / Python UI sidecar.
//! - Non-blocking background worker thread handles all disk I/O, SQLite WAL reads,
//!   log analysis, hygiene pruning, and `qqbot_core` daemon lifecycle operations.
//! - Supports `--home <path>`, `--smoke` / `--check` (headless CI verification), and `--version`.

mod backend;
mod fonts;
mod theme;
mod views;

use backend::{
    collect_snapshot, run_smoke, select_best_log_file, BackendWorker, DashboardSnapshot,
    StudioPrefs, WorkerCmd, WorkerEvent,
};
use eframe::egui;
use qqbot_core::{canonicalize_clean, APP_VERSION, STUDIO_VERSION};
use std::env;
use std::path::PathBuf;
use std::time::{Duration, Instant};
use theme::{Palette, ThemeKey};
use views::{
    render_advanced_yaml_hub, render_config_core, render_config_models, render_config_modules,
    render_dashboard, render_doctor, render_logs, render_personas_studio, render_settings,
    render_storage, NavPage, ViewState, NAV_GROUPS,
};

struct Toast {
    ok: bool,
    message: String,
    expires_at: Instant,
}

struct StudioApp {
    home: PathBuf,
    prefs: StudioPrefs,
    pal: Palette,
    applied_theme_key: ThemeKey,
    cjk_font: Option<PathBuf>,
    worker: BackendWorker,
    snapshot: DashboardSnapshot,
    state: ViewState,
    toast: Option<Toast>,
    last_refresh: Instant,
}

impl StudioApp {
    fn new(cc: &eframe::CreationContext<'_>, home: PathBuf) -> Self {
        let cjk_font = fonts::install_cjk_fonts(&cc.egui_ctx);
        let prefs_path = home.join("data/studio/appearance.json");
        let prefs = StudioPrefs::load(&prefs_path);
        let pal = theme::apply_theme(&cc.egui_ctx, &prefs);
        let applied_theme_key = ThemeKey::from_prefs(&prefs);

        let config_path = home.join("config.yaml");
        let snapshot = collect_snapshot(&home, &config_path);
        let worker = BackendWorker::spawn(home.clone(), cc.egui_ctx.clone());
        let mut state = ViewState::default();
        state.selected_log = select_best_log_file(&state.selected_log, &snapshot.log_files);
        worker.send(WorkerCmd::LoadLogTail {
            filename: state.selected_log.clone(),
            max_bytes: 96 * 1024,
        });

        Self {
            home,
            prefs,
            pal,
            applied_theme_key,
            cjk_font,
            worker,
            snapshot,
            state,
            toast: None,
            last_refresh: Instant::now(),
        }
    }

    fn process_events(&mut self) {
        for ev in self.worker.drain() {
            match ev {
                WorkerEvent::Snapshot(snap) => {
                    self.snapshot = *snap;
                    self.last_refresh = Instant::now();
                    let next_log =
                        select_best_log_file(&self.state.selected_log, &self.snapshot.log_files);
                    let log_changed = next_log != self.state.selected_log;
                    self.state.selected_log = next_log;
                    if (self.state.page == NavPage::Logs && self.state.log_auto_follow)
                        || log_changed
                    {
                        self.worker.send(WorkerCmd::LoadLogTail {
                            filename: self.state.selected_log.clone(),
                            max_bytes: 96 * 1024,
                        });
                    }
                }
                WorkerEvent::ConfigText(res) => match res {
                    Ok(txt) => {
                        self.state.sync_config_form_from_yaml(&txt);
                        self.state.config_saved_text = txt.clone();
                        self.state.config_text = txt;
                        self.state.config_content_ready = true;
                        self.state.config_draft_hash = 0;
                    }
                    Err(err) => {
                        if !self.state.config_content_ready {
                            self.state.config_loaded = false;
                        }
                        self.set_toast(false, err);
                    }
                },
                WorkerEvent::ConfigSaved(res) => {
                    if let Ok(saved) = res {
                        self.state.sync_config_form_from_yaml(&saved);
                        self.state.config_saved_text = saved;
                        self.state.config_content_ready = true;
                    }
                }
                WorkerEvent::PersonasText(res) => match res {
                    Ok(txt) => {
                        let keep_draft =
                            self.state.personas_content_ready && self.state.personas_dirty();
                        self.state.personas_saved_text = txt.clone();
                        if !keep_draft {
                            self.state.personas_text = txt;
                        }
                        self.state.personas_content_ready = true;
                    }
                    Err(err) => {
                        if !self.state.personas_content_ready {
                            self.state.personas_loaded = false;
                        }
                        self.set_toast(false, err);
                    }
                },
                WorkerEvent::PersonasSaved(res) => {
                    if let Ok(saved) = res {
                        self.state.personas_saved_text = saved;
                        self.state.personas_content_ready = true;
                    }
                }
                WorkerEvent::LogTail { filename, content } => {
                    if filename == self.state.selected_log {
                        match content {
                            Ok(txt) => self.state.log_content = txt,
                            Err(err) => self.set_toast(false, err),
                        }
                    }
                }
                WorkerEvent::TablePreview(res) => match res {
                    Ok(data) => {
                        self.state.table_preview = Some(data);
                        self.state.table_error = None;
                    }
                    Err(err) => self.state.table_error = Some(err),
                },
                WorkerEvent::PruneDone(res) => {
                    self.state.last_prune = Some(res);
                }
                WorkerEvent::CoreActionDone => {
                    self.state.core_action_busy = None;
                }
                WorkerEvent::Toast { ok, message } => self.set_toast(ok, message),
            }
        }
    }

    fn set_toast(&mut self, ok: bool, message: String) {
        self.toast = Some(Toast {
            ok,
            message,
            expires_at: Instant::now() + Duration::from_secs(6),
        });
    }
}

impl eframe::App for StudioApp {
    fn update(&mut self, ctx: &egui::Context, _frame: &mut eframe::Frame) {
        self.process_events();

        let refresh_interval = Duration::from_secs(self.prefs.auto_refresh_secs.clamp(2, 60));
        if self.last_refresh.elapsed() >= refresh_interval {
            self.last_refresh = Instant::now();
            self.worker.send(WorkerCmd::Refresh);
        }
        ctx.request_repaint_after(Duration::from_secs(1));

        let next_key = ThemeKey::from_prefs(&self.prefs);
        if next_key != self.applied_theme_key {
            self.pal = theme::apply_theme(ctx, &self.prefs);
            self.applied_theme_key = next_key;
        }
        let pal = self.pal;

        // Top bar
        egui::TopBottomPanel::top("studio_top_bar")
            .frame(
                egui::Frame::new()
                    .fill(pal.card_bg)
                    .stroke(egui::Stroke::new(1.0_f32, pal.card_stroke))
                    .inner_margin(egui::Margin::symmetric(14, 8)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        egui::RichText::new(format!("QQBot Studio {STUDIO_VERSION}"))
                            .strong()
                            .size(16.0)
                            .color(pal.accent),
                    );
                    theme::badge(ui, "Rust Native", pal.accent);
                    ui.label(
                        egui::RichText::new(format!(
                            "{} › {}",
                            self.state.page.group_label(),
                            self.state.page.label()
                        ))
                        .color(pal.muted)
                        .size(12.5),
                    );
                    if let Some(busy_msg) = &self.state.core_action_busy {
                        theme::badge(ui, busy_msg, pal.warn);
                    } else if self.snapshot.core.running {
                        theme::badge(
                            ui,
                            &format!("Core 运行中 · PID {}", self.snapshot.core.pid.unwrap_or(0)),
                            pal.ok,
                        );
                    } else {
                        theme::badge(ui, "Core 已停止", pal.muted);
                    }
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        ui.label(
                            egui::RichText::new(format!("上次刷新 {}", self.snapshot.refreshed_at))
                                .color(pal.muted)
                                .size(11.5),
                        );
                        let theme_btn = match self.prefs.theme {
                            backend::ThemeMode::Dark => "切至浅色",
                            backend::ThemeMode::Light => "切至深色",
                        };
                        if ui.small_button(theme_btn).clicked() {
                            self.prefs.theme = match self.prefs.theme {
                                backend::ThemeMode::Dark => backend::ThemeMode::Light,
                                backend::ThemeMode::Light => backend::ThemeMode::Dark,
                            };
                            self.worker.send(WorkerCmd::SavePrefs(self.prefs.clone()));
                        }
                    });
                });
            });

        // Bottom status bar / toast
        egui::TopBottomPanel::bottom("studio_bottom_bar")
            .frame(
                egui::Frame::new()
                    .fill(pal.card_bg)
                    .stroke(egui::Stroke::new(1.0_f32, pal.card_stroke))
                    .inner_margin(egui::Margin::symmetric(14, 6)),
            )
            .show(ctx, |ui| {
                ui.horizontal(|ui| {
                    ui.label(
                        egui::RichText::new(format!(
                            "目录: {} · Core v{APP_VERSION}",
                            self.home.display()
                        ))
                        .monospace()
                        .color(pal.muted)
                        .size(11.5),
                    );
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        if let Some(t) = &self.toast {
                            if Instant::now() < t.expires_at {
                                ui.label(
                                    egui::RichText::new(&t.message)
                                        .color(if t.ok { pal.ok } else { pal.danger })
                                        .strong()
                                        .size(12.0),
                                );
                            }
                        }
                    });
                });
            });

        // Left categorized navigation sidebar with quick filter
        egui::SidePanel::left("studio_sidebar")
            .resizable(false)
            .exact_width(188.0)
            .frame(
                egui::Frame::new()
                    .fill(pal.sidebar_bg)
                    .stroke(egui::Stroke::new(1.0_f32, pal.card_stroke))
                    .inner_margin(egui::Margin::same(10)),
            )
            .show(ctx, |ui| {
                ui.add(
                    egui::TextEdit::singleline(&mut self.state.nav_search)
                        .desired_width(f32::INFINITY)
                        .hint_text("快速定位页面..."),
                );
                ui.add_space(6.0);
                let kw = self.state.nav_search.trim().to_ascii_lowercase();
                egui::ScrollArea::vertical()
                    .id_salt("studio_nav_scroll")
                    .show(ui, |ui| {
                        for (group_name, pages) in NAV_GROUPS {
                            let visible: Vec<NavPage> = pages
                                .iter()
                                .copied()
                                .filter(|p| {
                                    kw.is_empty()
                                        || p.label().to_ascii_lowercase().contains(&kw)
                                        || p.keywords().to_ascii_lowercase().contains(&kw)
                                        || group_name.to_ascii_lowercase().contains(&kw)
                                })
                                .collect();
                            if visible.is_empty() {
                                continue;
                            }
                            ui.add_space(4.0);
                            ui.label(
                                egui::RichText::new(group_name)
                                    .color(pal.muted)
                                    .strong()
                                    .size(11.0),
                            );
                            ui.add_space(2.0);
                            for page in visible {
                                let selected = self.state.page == page;
                                let resp = ui.add_sized(
                                    [ui.available_width(), 32.0],
                                    egui::Button::new(
                                        egui::RichText::new(page.label()).size(13.0),
                                    )
                                    .selected(selected),
                                );
                                if resp.clicked() {
                                    self.state.page = page;
                                    if page == NavPage::Logs {
                                        self.worker.send(WorkerCmd::LoadLogTail {
                                            filename: self.state.selected_log.clone(),
                                            max_bytes: 96 * 1024,
                                        });
                                    } else if matches!(
                                        page,
                                        NavPage::ConfigCore
                                            | NavPage::ConfigModels
                                            | NavPage::ConfigModules
                                    ) && !self.state.config_loaded
                                    {
                                        self.state.config_loaded = true;
                                        self.worker.send(WorkerCmd::LoadConfigText);
                                    }
                                }
                                ui.add_space(2.0);
                            }
                            ui.add_space(4.0);
                        }
                    });
            });

        // Central content area
        egui::CentralPanel::default().show(ctx, |ui| {
            egui::ScrollArea::vertical()
                .id_salt("studio_central_scroll")
                .show(ui, |ui| {
                    ui.add_space(4.0);
                    match self.state.page {
                        NavPage::Dashboard => render_dashboard(
                            ui,
                            &pal,
                            &self.snapshot,
                            &self.worker,
                            &mut self.state,
                        ),
                        NavPage::Logs => {
                            render_logs(ui, &pal, &self.snapshot, &self.worker, &mut self.state)
                        }
                        NavPage::ConfigCore => render_config_core(
                            ui,
                            &pal,
                            &self.snapshot,
                            &self.worker,
                            &mut self.state,
                        ),
                        NavPage::ConfigModels => {
                            render_config_models(ui, &pal, &self.worker, &mut self.state)
                        }
                        NavPage::ConfigModules => {
                            render_config_modules(ui, &pal, &self.worker, &mut self.state)
                        }
                        NavPage::Personas => render_personas_studio(
                            ui,
                            &pal,
                            &self.snapshot,
                            &self.worker,
                            &mut self.state,
                        ),
                        NavPage::AdvancedYaml => render_advanced_yaml_hub(
                            ui,
                            &pal,
                            &self.snapshot,
                            &self.worker,
                            &mut self.state,
                            &self.home,
                        ),
                        NavPage::Storage => {
                            render_storage(ui, &pal, &self.snapshot, &self.worker, &mut self.state)
                        }
                        NavPage::Doctor => {
                            render_doctor(ui, &pal, &self.snapshot, &self.worker, &mut self.state)
                        }
                        NavPage::Settings => render_settings(
                            ui,
                            &pal,
                            &mut self.prefs,
                            &self.worker,
                            &self.home,
                            self.cjk_font.as_deref(),
                        ),
                    }
                });
        });

        if let Some((ok, message)) = self.state.pending_toast.take() {
            self.set_toast(ok, message);
        }
    }
}

fn infer_home_dir_with_exe(initial: PathBuf, exe_path: Option<&std::path::Path>) -> PathBuf {
    if initial.join("config.yaml").is_file() {
        return initial;
    }
    if initial.join("data/config.yaml").is_file() {
        return initial.join("data");
    }
    if let Some(exe) = exe_path {
        for anc in exe.ancestors().skip(1) {
            if anc.join("config.yaml").is_file() {
                return anc.to_path_buf();
            }
            if anc.join("data/config.yaml").is_file() {
                return anc.join("data");
            }
            if anc.join("config.yaml.example").is_file() {
                return anc.to_path_buf();
            }
        }
    }
    if initial.join("config.yaml.example").is_file() {
        return initial;
    }
    initial
}

fn infer_home_dir(initial: PathBuf) -> PathBuf {
    let exe = env::current_exe().ok();
    infer_home_dir_with_exe(initial, exe.as_deref())
}

fn main() -> anyhow::Result<()> {
    let args: Vec<String> = env::args().skip(1).collect();
    let mut home = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let mut explicit_home = false;
    let mut smoke = false;
    let mut show_version = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--home" => {
                i += 1;
                if let Some(v) = args.get(i) {
                    home = PathBuf::from(v);
                    explicit_home = true;
                }
            }
            s if s.starts_with("--home=") => {
                home = PathBuf::from(&s["--home=".len()..]);
                explicit_home = true;
            }
            "--smoke" | "--check" => smoke = true,
            "--version" | "-V" => show_version = true,
            _ => {}
        }
        i += 1;
    }

    if show_version {
        println!("{APP_VERSION}");
        return Ok(());
    }

    if !explicit_home {
        if let Ok(env_home) = env::var("QQBOT_HOME") {
            let trimmed = env_home.trim();
            if !trimmed.is_empty() {
                home = PathBuf::from(trimmed);
                explicit_home = true;
            }
        }
    }
    if !explicit_home {
        home = infer_home_dir(home);
    }
    let home = canonicalize_clean(&home);

    if smoke {
        let rep = run_smoke(&home);
        println!("{}", serde_json::to_string_pretty(&rep)?);
        if rep.get("ok").and_then(|v| v.as_bool()) != Some(true) {
            std::process::exit(1);
        }
        return Ok(());
    }

    let options = eframe::NativeOptions {
        viewport: egui::ViewportBuilder::default()
            .with_title(format!("QQBot Studio {STUDIO_VERSION}"))
            .with_inner_size([1240.0, 820.0])
            .with_min_inner_size([920.0, 620.0]),
        ..Default::default()
    };

    let home_for_app = home.clone();
    eframe::run_native(
        &format!("QQBot Studio {STUDIO_VERSION}"),
        options,
        Box::new(move |cc| Ok(Box::new(StudioApp::new(cc, home_for_app)))),
    )
    .map_err(|e| anyhow::anyhow!("启动原生 Rust GUI 失败: {e}"))?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn infer_home_dir_prefers_portable_data_config_over_example_template() {
        let root = env::temp_dir().join(format!(
            "qqbot-studio-home-infer-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&root);
        let data = root.join("data");
        fs::create_dir_all(&data).expect("mkdir data");
        fs::write(root.join("config.yaml.example"), "bot:\n  mode: official\n").expect("example");
        fs::write(data.join("config.yaml"), "bot:\n  mode: agent\n").expect("portable cfg");

        let exe = root.join("qqbot_studio.exe");
        assert_eq!(infer_home_dir_with_exe(root.clone(), Some(&exe)), data);

        // When root itself has config.yaml (source checkout), root takes priority.
        fs::write(root.join("config.yaml"), "bot:\n  mode: onebot\n").expect("dev cfg");
        assert_eq!(infer_home_dir_with_exe(root.clone(), Some(&exe)), root);

        let _ = fs::remove_dir_all(&root);
    }
}
