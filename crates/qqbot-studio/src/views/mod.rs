//! Native egui views for QQBot Studio v6 (categorized navigation + interactive forms).

pub mod config;
pub mod config_forms;
pub mod dashboard;
pub mod logs;
pub mod maintenance;
pub mod personas_studio;

pub use config::render_advanced_yaml_hub;
pub use config_forms::{
    render_config_core, render_config_models, render_config_modules, ConfigFormValues,
};
pub use dashboard::render_dashboard;
pub use logs::{render_logs, CachedLogLine};
pub use maintenance::{render_doctor, render_settings, render_storage};
pub use personas_studio::{render_personas_studio, PersonaEditorState};

use crate::backend::TablePreviewData;
use crate::theme::{badge, Palette};
use egui::{RichText, Ui};
use qqbot_core::config::ConfigHealthIssue;
use qqbot_core::hygiene::PruneResult;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::path::PathBuf;

pub(crate) fn hash_text(s: &str) -> u64 {
    let mut h = DefaultHasher::new();
    s.hash(&mut h);
    h.finish()
}

pub(crate) fn flag_row(ui: &mut Ui, pal: &Palette, name: &str, enabled: bool) {
    ui.label(RichText::new(name).size(12.5));
    let (lbl, col) = if enabled {
        ("已启用", pal.ok)
    } else {
        ("未启用", pal.muted)
    };
    badge(ui, lbl, col);
    ui.end_row();
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NavPage {
    // 运行监控
    Dashboard,
    Logs,
    // 核心配置
    ConfigCore,
    ConfigModels,
    ConfigModules,
    Personas,
    AdvancedYaml,
    // 系统运维
    Storage,
    Doctor,
    Settings,
}

pub const NAV_GROUPS: [(&str, &[NavPage]); 3] = [
    ("运行监控", &[NavPage::Dashboard, NavPage::Logs]),
    (
        "核心配置",
        &[
            NavPage::ConfigCore,
            NavPage::ConfigModels,
            NavPage::ConfigModules,
            NavPage::Personas,
            NavPage::AdvancedYaml,
        ],
    ),
    (
        "系统运维",
        &[NavPage::Storage, NavPage::Doctor, NavPage::Settings],
    ),
];

impl NavPage {
    pub fn label(self) -> &'static str {
        match self {
            NavPage::Dashboard => "总控台",
            NavPage::Logs => "实时日志",
            NavPage::ConfigCore => "基础与连接",
            NavPage::ConfigModels => "模型与后端",
            NavPage::ConfigModules => "功能模块",
            NavPage::Personas => "人设工坊",
            NavPage::AdvancedYaml => "高级 YAML",
            NavPage::Storage => "数据与记忆",
            NavPage::Doctor => "诊断与清理",
            NavPage::Settings => "外观与关于",
        }
    }

    pub fn group_label(self) -> &'static str {
        match self {
            NavPage::Dashboard | NavPage::Logs => "运行监控",
            NavPage::ConfigCore
            | NavPage::ConfigModels
            | NavPage::ConfigModules
            | NavPage::Personas
            | NavPage::AdvancedYaml => "核心配置",
            NavPage::Storage | NavPage::Doctor | NavPage::Settings => "系统运维",
        }
    }

    pub fn keywords(self) -> &'static str {
        match self {
            NavPage::Dashboard => "总控台 概览 状态 启动 停止 dashboard",
            NavPage::Logs => "日志 报错 崩溃 追踪 logs error",
            NavPage::ConfigCore => "基础 连接 onebot napcat qq 主人 模式 core",
            NavPage::ConfigModels => "模型 后端 agy gemini mcp openai deepseek model",
            NavPage::ConfigModules => "模块 开关 记忆 语音 直播 vtuber 表情 沙箱 modules",
            NavPage::Personas => "人设 工坊 提示词 预设 角色 persona prompt",
            NavPage::AdvancedYaml => "yaml 高级 原始 配置 备份 config personas",
            NavPage::Storage => "数据 记忆 sqlite wal 表 storage",
            NavPage::Doctor => "诊断 清理 卫生 锁 模型目录 doctor hygiene",
            NavPage::Settings => "外观 主题 字体 缩放 关于 settings",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum YamlSubTab {
    ConfigYaml,
    PersonasYaml,
}

pub struct ViewState {
    pub page: NavPage,
    pub yaml_subtab: YamlSubTab,
    pub nav_search: String,
    pub core_action_busy: Option<String>,
    pub config_text: String,
    pub config_saved_text: String,
    pub config_loaded: bool,
    pub config_content_ready: bool,
    pub config_draft_hash: u64,
    pub config_draft_issues: Vec<ConfigHealthIssue>,
    pub config_form: ConfigFormValues,
    pub config_form_baseline: ConfigFormValues,
    pub config_search: String,
    pub selected_yaml_section: Option<String>,
    pub personas_text: String,
    pub personas_saved_text: String,
    pub personas_loaded: bool,
    pub personas_content_ready: bool,
    pub persona_editor: PersonaEditorState,
    pub selected_log: String,
    pub log_content: String,
    pub log_filter_level: String,
    pub log_search: String,
    pub log_auto_follow: bool,
    pub log_cache_key: (u64, String, String),
    pub log_total_lines: usize,
    pub log_filtered_lines: Vec<CachedLogLine>,
    pub selected_db_path: Option<PathBuf>,
    pub selected_table: String,
    pub table_preview: Option<TablePreviewData>,
    pub table_error: Option<String>,
    pub last_prune: Option<PruneResult>,
    pub model_search: String,
    pub pending_toast: Option<(bool, String)>,
}

impl Default for ViewState {
    fn default() -> Self {
        Self {
            page: NavPage::Dashboard,
            yaml_subtab: YamlSubTab::ConfigYaml,
            nav_search: String::new(),
            core_action_busy: None,
            config_text: String::new(),
            config_saved_text: String::new(),
            config_loaded: false,
            config_content_ready: false,
            config_draft_hash: 0,
            config_draft_issues: Vec::new(),
            config_form: ConfigFormValues::default(),
            config_form_baseline: ConfigFormValues::default(),
            config_search: String::new(),
            selected_yaml_section: None,
            personas_text: String::new(),
            personas_saved_text: String::new(),
            personas_loaded: false,
            personas_content_ready: false,
            persona_editor: PersonaEditorState::default(),
            selected_log: "core_runtime.log".to_string(),
            log_content: String::new(),
            log_filter_level: "ALL".to_string(),
            log_search: String::new(),
            log_auto_follow: true,
            log_cache_key: (0, String::new(), String::new()),
            log_total_lines: 0,
            log_filtered_lines: Vec::new(),
            selected_db_path: None,
            selected_table: String::new(),
            table_preview: None,
            table_error: None,
            last_prune: None,
            model_search: String::new(),
            pending_toast: None,
        }
    }
}

impl ViewState {
    pub fn config_dirty(&self) -> bool {
        self.config_content_ready && self.config_text != self.config_saved_text
    }

    pub fn personas_dirty(&self) -> bool {
        self.personas_content_ready && self.personas_text != self.personas_saved_text
    }

    pub fn sync_config_form_from_yaml(&mut self, yaml: &str) {
        let parsed = ConfigFormValues::from_yaml(yaml);
        self.config_form_baseline = parsed.clone();
        self.config_form = parsed;
    }
}

pub(crate) fn format_duration(secs: u64) -> String {
    if secs < 60 {
        format!("{secs}s")
    } else if secs < 3600 {
        format!("{}m{}s", secs / 60, secs % 60)
    } else {
        format!("{}h{}m", secs / 3600, (secs % 3600) / 60)
    }
}

pub(crate) fn truncate_chars(s: &str, max_chars: usize) -> String {
    let mut chars = s.chars();
    let head: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{head}…")
    } else {
        head
    }
}

#[cfg(test)]
mod tests {
    use super::config_forms::ConfigFormValues;
    use super::logs::{filter_log_lines, LogSeverity};
    use qqbot_core::yaml_edit::apply_yaml_patches;

    #[test]
    fn filter_log_lines_classifies_and_filters_accurately() {
        let sample = "INFO boot ok\nWARNING slow db\nERROR crash boom\nTraceback (most recent)\n";
        let (total, all) = filter_log_lines(sample, "ALL", "");
        assert_eq!(total, 4);
        assert_eq!(all.len(), 4);
        assert_eq!(all[0].severity, LogSeverity::Normal);
        assert_eq!(all[1].severity, LogSeverity::Warn);
        assert_eq!(all[2].severity, LogSeverity::Error);
        assert_eq!(all[3].severity, LogSeverity::Error);

        let (_, errs) = filter_log_lines(sample, "ERROR", "");
        assert_eq!(errs.len(), 2);

        let (_, searched) = filter_log_lines(sample, "ALL", "SLOW");
        assert_eq!(searched.len(), 1);
        assert_eq!(searched[0].text, "WARNING slow db");
    }

    #[test]
    fn config_form_diff_patches_roundtrip_yaml() {
        let sample = "bot:\n  mode: onebot\n  master_id: '111'\n  autonomous_enabled: true\nagy_cli:\n  model: gemini-helium-medium\n  group_sandbox: true\n";
        let base = ConfigFormValues::from_yaml(sample);
        let mut edited = base.clone();
        edited.bot_master_id = "222".to_string();
        edited.agy_cli_model = "gemini-4-neon-high".to_string();
        edited.bot_autonomous_enabled = false;
        let patches = edited.diff_patches(&base);
        assert_eq!(patches.len(), 3);
        let updated = apply_yaml_patches(sample, &patches);
        let reparsed = ConfigFormValues::from_yaml(&updated);
        assert_eq!(reparsed.bot_master_id, "222");
        assert_eq!(reparsed.agy_cli_model, "gemini-4-neon-high");
        assert!(!reparsed.bot_autonomous_enabled);
        assert!(reparsed.agy_cli_group_sandbox);
    }
}
