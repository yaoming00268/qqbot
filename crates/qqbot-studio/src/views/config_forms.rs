//! Human-friendly interactive visual forms for `config.yaml`.
//!
//! All changes are diffed against the loaded baseline and persisted via
//! comment-preserving `yaml_edit::apply_yaml_patches` so user comments,
//! ordering, and secrets are never stripped or echoed.

use crate::backend::{BackendWorker, DashboardSnapshot, WorkerCmd};
use crate::theme::{badge, card_frame, Palette};
use egui::{ComboBox, RichText, TextEdit, Ui};
use qqbot_core::fallback_models_studio_json;
use qqbot_core::yaml_edit::{
    read_yaml_bool, read_yaml_i64, read_yaml_string, YamlPatch, YamlScalar,
};
use std::sync::OnceLock;

use super::{NavPage, ViewState};

fn builtin_model_ids() -> &'static [(String, String)] {
    static MODELS: OnceLock<Vec<(String, String)>> = OnceLock::new();
    MODELS.get_or_init(|| {
        let mut out = Vec::new();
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
                if !id.is_empty() {
                    out.push((id, label));
                }
            }
        }
        out
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConfigFormValues {
    // Core & Connection
    pub bot_mode: String,
    pub bot_master_id: String,
    pub bot_name: String,
    pub onebot_enabled: bool,
    pub onebot_ws_url: String,
    pub onebot_active_account: String,
    pub onebot_reconnect_interval: i64,
    pub onebot_napcat_path: String,
    pub qq_appid: String,
    pub qq_secret_env: String,
    pub bot_autonomous_enabled: bool,
    pub bot_self_activity_enabled: bool,
    pub bot_memory_enabled: bool,
    pub bot_enable_action_descriptions: bool,
    pub bot_reply_char_limit: i64,
    pub bot_max_reply_length: i64,
    pub bot_backlog_interrupt_messages: i64,
    pub bot_proactive_daily_cap: i64,

    // Models & Backends
    pub model_backend: String,
    pub agent_backend: String,
    pub model_routing_enabled: bool,
    pub agy_cli_model: String,
    pub agy_cli_effort: String,
    pub agy_cli_execution_mode: String,
    pub agy_cli_group_execution_mode: String,
    pub agy_cli_group_sandbox: bool,
    pub agy_cli_allow_dangerous_skip_permissions: bool,
    pub agy_cli_transport: String,
    pub web_worker_enabled: bool,
    pub web_worker_model: String,
    pub media_gemini_web_model: String,
    pub openai_enabled: bool,
    pub openai_base_url: String,
    pub openai_model: String,
    pub dsh_enabled: bool,
    pub dsh_model: String,
    pub ag_default_model: String,
    pub ag_subagent_model: String,
    pub ag_ls_address: String,

    // Feature Modules
    pub memory_v2_enabled: bool,
    pub group_ops_enabled: bool,
    pub plugins_enabled: bool,
    pub media_enabled: bool,
    pub media_image_enabled: bool,
    pub media_video_enabled: bool,
    pub media_video_generation_enabled: bool,
    pub stickers_enabled: bool,
    pub voice_enabled: bool,
    pub voice_provider: String,
    pub voice_endpoint: String,
    pub bilibili_enabled: bool,
    pub bilibili_room_id: i64,
    pub bilibili_auto_listen: bool,
    pub bilibili_auto_reply: bool,
    pub vtuber_enabled: bool,
    pub vtuber_host: String,
    pub vtuber_port: i64,
    pub agent_enabled: bool,
    pub agent_autonomous_model_enabled: bool,
    pub sandbox_enabled: bool,
    pub sandbox_mode: String,
    pub emotion_enabled: bool,
}

impl Default for ConfigFormValues {
    fn default() -> Self {
        Self {
            bot_mode: "onebot".to_string(),
            bot_master_id: String::new(),
            bot_name: String::new(),
            onebot_enabled: true,
            onebot_ws_url: "ws://127.0.0.1:3001".to_string(),
            onebot_active_account: "account_1".to_string(),
            onebot_reconnect_interval: 5,
            onebot_napcat_path: String::new(),
            qq_appid: String::new(),
            qq_secret_env: "QQ_BOT_SECRET".to_string(),
            bot_autonomous_enabled: true,
            bot_self_activity_enabled: false,
            bot_memory_enabled: true,
            bot_enable_action_descriptions: false,
            bot_reply_char_limit: 0,
            bot_max_reply_length: 1200,
            bot_backlog_interrupt_messages: 3,
            bot_proactive_daily_cap: 2,
            model_backend: "agy_cli".to_string(),
            agent_backend: "gemini_web_worker".to_string(),
            model_routing_enabled: true,
            agy_cli_model: "gemini-helium-medium".to_string(),
            agy_cli_effort: "medium".to_string(),
            agy_cli_execution_mode: "unrestricted".to_string(),
            agy_cli_group_execution_mode: "unrestricted".to_string(),
            agy_cli_group_sandbox: false,
            agy_cli_allow_dangerous_skip_permissions: true,
            agy_cli_transport: "stream-json".to_string(),
            web_worker_enabled: true,
            web_worker_model: "auto".to_string(),
            media_gemini_web_model: "pro".to_string(),
            openai_enabled: false,
            openai_base_url: String::new(),
            openai_model: "gpt-4o-mini".to_string(),
            dsh_enabled: false,
            dsh_model: "deepseek-v4-flash".to_string(),
            ag_default_model: "flash".to_string(),
            ag_subagent_model: "flash".to_string(),
            ag_ls_address: String::new(),
            memory_v2_enabled: true,
            group_ops_enabled: true,
            plugins_enabled: true,
            media_enabled: true,
            media_image_enabled: true,
            media_video_enabled: true,
            media_video_generation_enabled: false,
            stickers_enabled: true,
            voice_enabled: false,
            voice_provider: "gpt_sovits_v2".to_string(),
            voice_endpoint: "http://127.0.0.1:9881".to_string(),
            bilibili_enabled: false,
            bilibili_room_id: 0,
            bilibili_auto_listen: false,
            bilibili_auto_reply: false,
            vtuber_enabled: false,
            vtuber_host: "127.0.0.1".to_string(),
            vtuber_port: 9882,
            agent_enabled: false,
            agent_autonomous_model_enabled: false,
            sandbox_enabled: true,
            sandbox_mode: "background".to_string(),
            emotion_enabled: false,
        }
    }
}

impl ConfigFormValues {
    pub fn from_yaml(yaml: &str) -> Self {
        let d = Self::default();
        Self {
            bot_mode: read_yaml_string(yaml, &["bot", "mode"], &d.bot_mode),
            bot_master_id: read_yaml_string(yaml, &["bot", "master_id"], &d.bot_master_id),
            bot_name: read_yaml_string(yaml, &["bot", "bot_name"], &d.bot_name),
            onebot_enabled: read_yaml_bool(yaml, &["onebot", "enabled"], d.onebot_enabled),
            onebot_ws_url: read_yaml_string(yaml, &["onebot", "ws_url"], &d.onebot_ws_url),
            onebot_active_account: read_yaml_string(
                yaml,
                &["onebot", "active_account"],
                &d.onebot_active_account,
            ),
            onebot_reconnect_interval: read_yaml_i64(
                yaml,
                &["onebot", "reconnect_interval"],
                d.onebot_reconnect_interval,
            ),
            onebot_napcat_path: read_yaml_string(
                yaml,
                &["onebot", "napcat_path"],
                &d.onebot_napcat_path,
            ),
            qq_appid: read_yaml_string(yaml, &["qq", "appid"], &d.qq_appid),
            qq_secret_env: read_yaml_string(yaml, &["qq", "secret_env"], &d.qq_secret_env),
            bot_autonomous_enabled: read_yaml_bool(
                yaml,
                &["bot", "autonomous_enabled"],
                d.bot_autonomous_enabled,
            ),
            bot_self_activity_enabled: read_yaml_bool(
                yaml,
                &["bot", "self_activity_enabled"],
                d.bot_self_activity_enabled,
            ),
            bot_memory_enabled: read_yaml_bool(
                yaml,
                &["bot", "memory_enabled"],
                d.bot_memory_enabled,
            ),
            bot_enable_action_descriptions: read_yaml_bool(
                yaml,
                &["bot", "enable_action_descriptions"],
                d.bot_enable_action_descriptions,
            ),
            bot_reply_char_limit: read_yaml_i64(
                yaml,
                &["bot", "reply_char_limit"],
                d.bot_reply_char_limit,
            ),
            bot_max_reply_length: read_yaml_i64(
                yaml,
                &["bot", "max_reply_length"],
                d.bot_max_reply_length,
            ),
            bot_backlog_interrupt_messages: read_yaml_i64(
                yaml,
                &["bot", "backlog_interrupt_messages"],
                d.bot_backlog_interrupt_messages,
            ),
            bot_proactive_daily_cap: read_yaml_i64(
                yaml,
                &["bot", "proactive_daily_cap"],
                d.bot_proactive_daily_cap,
            ),
            model_backend: read_yaml_string(
                yaml,
                &["model_backend", "backend"],
                &d.model_backend,
            ),
            agent_backend: read_yaml_string(
                yaml,
                &["model_backend", "agent_backend"],
                &d.agent_backend,
            ),
            model_routing_enabled: read_yaml_bool(
                yaml,
                &["model_routing", "enabled"],
                d.model_routing_enabled,
            ),
            agy_cli_model: read_yaml_string(yaml, &["agy_cli", "model"], &d.agy_cli_model),
            agy_cli_effort: read_yaml_string(yaml, &["agy_cli", "effort"], &d.agy_cli_effort),
            agy_cli_execution_mode: read_yaml_string(
                yaml,
                &["agy_cli", "execution_mode"],
                &d.agy_cli_execution_mode,
            ),
            agy_cli_group_execution_mode: read_yaml_string(
                yaml,
                &["agy_cli", "group_execution_mode"],
                &d.agy_cli_group_execution_mode,
            ),
            agy_cli_group_sandbox: read_yaml_bool(
                yaml,
                &["agy_cli", "group_sandbox"],
                d.agy_cli_group_sandbox,
            ),
            agy_cli_allow_dangerous_skip_permissions: read_yaml_bool(
                yaml,
                &["agy_cli", "allow_dangerous_skip_permissions"],
                d.agy_cli_allow_dangerous_skip_permissions,
            ),
            agy_cli_transport: read_yaml_string(
                yaml,
                &["agy_cli", "transport"],
                &d.agy_cli_transport,
            ),
            web_worker_enabled: read_yaml_bool(
                yaml,
                &["gemini_web_worker", "enabled"],
                d.web_worker_enabled,
            ),
            web_worker_model: read_yaml_string(
                yaml,
                &["gemini_web_worker", "model"],
                &d.web_worker_model,
            ),
            media_gemini_web_model: read_yaml_string(
                yaml,
                &["media", "gemini_web", "model"],
                &d.media_gemini_web_model,
            ),
            openai_enabled: read_yaml_bool(
                yaml,
                &["openai_compatible", "enabled"],
                d.openai_enabled,
            ),
            openai_base_url: read_yaml_string(
                yaml,
                &["openai_compatible", "base_url"],
                &d.openai_base_url,
            ),
            openai_model: read_yaml_string(
                yaml,
                &["openai_compatible", "model"],
                &d.openai_model,
            ),
            dsh_enabled: read_yaml_bool(yaml, &["deepseek_harness", "enabled"], d.dsh_enabled),
            dsh_model: read_yaml_string(yaml, &["deepseek_harness", "model"], &d.dsh_model),
            ag_default_model: read_yaml_string(
                yaml,
                &["antigravity", "default_model"],
                &d.ag_default_model,
            ),
            ag_subagent_model: read_yaml_string(
                yaml,
                &["antigravity", "subagent_model"],
                &d.ag_subagent_model,
            ),
            ag_ls_address: read_yaml_string(
                yaml,
                &["antigravity", "ls_address"],
                &d.ag_ls_address,
            ),
            memory_v2_enabled: read_yaml_bool(
                yaml,
                &["memory_v2", "enabled"],
                d.memory_v2_enabled,
            ),
            group_ops_enabled: read_yaml_bool(
                yaml,
                &["group_ops", "enabled"],
                d.group_ops_enabled,
            ),
            plugins_enabled: read_yaml_bool(yaml, &["plugins", "enabled"], d.plugins_enabled),
            media_enabled: read_yaml_bool(yaml, &["media", "enabled"], d.media_enabled),
            media_image_enabled: read_yaml_bool(
                yaml,
                &["media", "image_enabled"],
                d.media_image_enabled,
            ),
            media_video_enabled: read_yaml_bool(
                yaml,
                &["media", "video_enabled"],
                d.media_video_enabled,
            ),
            media_video_generation_enabled: read_yaml_bool(
                yaml,
                &["media", "video_generation_enabled"],
                d.media_video_generation_enabled,
            ),
            stickers_enabled: read_yaml_bool(yaml, &["stickers", "enabled"], d.stickers_enabled),
            voice_enabled: read_yaml_bool(yaml, &["voice", "enabled"], d.voice_enabled),
            voice_provider: read_yaml_string(yaml, &["voice", "provider"], &d.voice_provider),
            voice_endpoint: read_yaml_string(yaml, &["voice", "endpoint"], &d.voice_endpoint),
            bilibili_enabled: read_yaml_bool(yaml, &["bilibili", "enabled"], d.bilibili_enabled),
            bilibili_room_id: read_yaml_i64(yaml, &["bilibili", "room_id"], d.bilibili_room_id),
            bilibili_auto_listen: read_yaml_bool(
                yaml,
                &["bilibili", "auto_listen"],
                d.bilibili_auto_listen,
            ),
            bilibili_auto_reply: read_yaml_bool(
                yaml,
                &["bilibili", "auto_reply"],
                d.bilibili_auto_reply,
            ),
            vtuber_enabled: read_yaml_bool(yaml, &["vtuber", "enabled"], d.vtuber_enabled),
            vtuber_host: read_yaml_string(yaml, &["vtuber", "host"], &d.vtuber_host),
            vtuber_port: read_yaml_i64(yaml, &["vtuber", "port"], d.vtuber_port),
            agent_enabled: read_yaml_bool(yaml, &["agent", "enabled"], d.agent_enabled),
            agent_autonomous_model_enabled: read_yaml_bool(
                yaml,
                &["agent", "autonomous_model_enabled"],
                d.agent_autonomous_model_enabled,
            ),
            sandbox_enabled: read_yaml_bool(yaml, &["sandbox", "enabled"], d.sandbox_enabled),
            sandbox_mode: read_yaml_string(yaml, &["sandbox", "mode"], &d.sandbox_mode),
            emotion_enabled: read_yaml_bool(yaml, &["emotion", "enabled"], d.emotion_enabled),
        }
    }

    pub fn diff_patches(&self, baseline: &Self) -> Vec<YamlPatch> {
        let mut patches = Vec::new();
        macro_rules! cmp_str {
            ($field:ident, $path:expr) => {
                if self.$field != baseline.$field {
                    patches.push(YamlPatch::str($path, self.$field.trim().to_string()));
                }
            };
        }
        macro_rules! cmp_bool {
            ($field:ident, $path:expr) => {
                if self.$field != baseline.$field {
                    patches.push(YamlPatch::bool($path, self.$field));
                }
            };
        }
        macro_rules! cmp_int {
            ($field:ident, $path:expr) => {
                if self.$field != baseline.$field {
                    patches.push(YamlPatch::int($path, self.$field));
                }
            };
        }

        cmp_str!(bot_mode, &["bot", "mode"]);
        cmp_str!(bot_master_id, &["bot", "master_id"]);
        cmp_str!(bot_name, &["bot", "bot_name"]);
        cmp_bool!(onebot_enabled, &["onebot", "enabled"]);
        cmp_str!(onebot_ws_url, &["onebot", "ws_url"]);
        cmp_str!(onebot_active_account, &["onebot", "active_account"]);
        cmp_int!(onebot_reconnect_interval, &["onebot", "reconnect_interval"]);
        cmp_str!(onebot_napcat_path, &["onebot", "napcat_path"]);
        cmp_str!(qq_appid, &["qq", "appid"]);
        cmp_str!(qq_secret_env, &["qq", "secret_env"]);
        cmp_bool!(bot_autonomous_enabled, &["bot", "autonomous_enabled"]);
        cmp_bool!(bot_self_activity_enabled, &["bot", "self_activity_enabled"]);
        cmp_bool!(bot_memory_enabled, &["bot", "memory_enabled"]);
        cmp_bool!(
            bot_enable_action_descriptions,
            &["bot", "enable_action_descriptions"]
        );
        cmp_int!(bot_reply_char_limit, &["bot", "reply_char_limit"]);
        cmp_int!(bot_max_reply_length, &["bot", "max_reply_length"]);
        cmp_int!(
            bot_backlog_interrupt_messages,
            &["bot", "backlog_interrupt_messages"]
        );
        cmp_int!(bot_proactive_daily_cap, &["bot", "proactive_daily_cap"]);

        cmp_str!(model_backend, &["model_backend", "backend"]);
        cmp_str!(agent_backend, &["model_backend", "agent_backend"]);
        cmp_bool!(model_routing_enabled, &["model_routing", "enabled"]);
        cmp_str!(agy_cli_model, &["agy_cli", "model"]);
        cmp_str!(agy_cli_effort, &["agy_cli", "effort"]);
        cmp_str!(agy_cli_execution_mode, &["agy_cli", "execution_mode"]);
        cmp_str!(
            agy_cli_group_execution_mode,
            &["agy_cli", "group_execution_mode"]
        );
        cmp_bool!(agy_cli_group_sandbox, &["agy_cli", "group_sandbox"]);
        cmp_bool!(
            agy_cli_allow_dangerous_skip_permissions,
            &["agy_cli", "allow_dangerous_skip_permissions"]
        );
        cmp_str!(agy_cli_transport, &["agy_cli", "transport"]);
        cmp_bool!(web_worker_enabled, &["gemini_web_worker", "enabled"]);
        cmp_str!(web_worker_model, &["gemini_web_worker", "model"]);
        cmp_str!(media_gemini_web_model, &["media", "gemini_web", "model"]);
        cmp_bool!(openai_enabled, &["openai_compatible", "enabled"]);
        cmp_str!(openai_base_url, &["openai_compatible", "base_url"]);
        cmp_str!(openai_model, &["openai_compatible", "model"]);
        cmp_bool!(dsh_enabled, &["deepseek_harness", "enabled"]);
        cmp_str!(dsh_model, &["deepseek_harness", "model"]);
        cmp_str!(ag_default_model, &["antigravity", "default_model"]);
        cmp_str!(ag_subagent_model, &["antigravity", "subagent_model"]);
        cmp_str!(ag_ls_address, &["antigravity", "ls_address"]);

        cmp_bool!(memory_v2_enabled, &["memory_v2", "enabled"]);
        cmp_bool!(group_ops_enabled, &["group_ops", "enabled"]);
        cmp_bool!(plugins_enabled, &["plugins", "enabled"]);
        cmp_bool!(media_enabled, &["media", "enabled"]);
        cmp_bool!(media_image_enabled, &["media", "image_enabled"]);
        cmp_bool!(media_video_enabled, &["media", "video_enabled"]);
        cmp_bool!(
            media_video_generation_enabled,
            &["media", "video_generation_enabled"]
        );
        cmp_bool!(stickers_enabled, &["stickers", "enabled"]);
        cmp_bool!(voice_enabled, &["voice", "enabled"]);
        cmp_str!(voice_provider, &["voice", "provider"]);
        cmp_str!(voice_endpoint, &["voice", "endpoint"]);
        cmp_bool!(bilibili_enabled, &["bilibili", "enabled"]);
        cmp_int!(bilibili_room_id, &["bilibili", "room_id"]);
        cmp_bool!(bilibili_auto_listen, &["bilibili", "auto_listen"]);
        cmp_bool!(bilibili_auto_reply, &["bilibili", "auto_reply"]);
        cmp_bool!(vtuber_enabled, &["vtuber", "enabled"]);
        cmp_str!(vtuber_host, &["vtuber", "host"]);
        cmp_int!(vtuber_port, &["vtuber", "port"]);
        cmp_bool!(agent_enabled, &["agent", "enabled"]);
        cmp_bool!(
            agent_autonomous_model_enabled,
            &["agent", "autonomous_model_enabled"]
        );
        cmp_bool!(sandbox_enabled, &["sandbox", "enabled"]);
        cmp_str!(sandbox_mode, &["sandbox", "mode"]);
        cmp_bool!(emotion_enabled, &["emotion", "enabled"]);

        let _ = YamlScalar::Bool(false); // keep enum imported cleanly if macros change
        patches
    }
}

fn ensure_config_loaded(worker: &BackendWorker, state: &mut ViewState) {
    if !state.config_loaded {
        state.config_loaded = true;
        worker.send(WorkerCmd::LoadConfigText);
    }
}

fn render_form_toolbar(
    ui: &mut Ui,
    pal: &Palette,
    title: &str,
    subtitle: &str,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    let pending = state.config_form.diff_patches(&state.config_form_baseline);
    let dirty_count = pending.len();

    ui.horizontal_wrapped(|ui| {
        ui.heading(title);
        if dirty_count > 0 {
            badge(ui, &format!("{dirty_count} 项未保存"), pal.warn);
        } else {
            badge(ui, "已与磁盘同步", pal.ok);
        }
    });
    ui.label(RichText::new(subtitle).color(pal.muted).size(12.0));
    ui.add_space(4.0);
    ui.horizontal_wrapped(|ui| {
        let save_btn = ui.add_enabled(
            dirty_count > 0 && state.config_content_ready,
            egui::Button::new(
                RichText::new("保存更改").color(if dirty_count > 0 { pal.ok } else { pal.muted }),
            ),
        );
        if save_btn.clicked() {
            worker.send(WorkerCmd::SaveConfigPatches(pending));
        }
        if ui
            .add_enabled(dirty_count > 0, egui::Button::new("还原修改"))
            .clicked()
        {
            state.config_form = state.config_form_baseline.clone();
        }
        if ui.button("重新加载").clicked() {
            worker.send(WorkerCmd::LoadConfigText);
        }
        if ui.button("切至高级 YAML").clicked() {
            state.page = NavPage::AdvancedYaml;
            state.yaml_subtab = super::YamlSubTab::ConfigYaml;
            ensure_config_loaded(worker, state);
        }
        ui.add_space(8.0);
        ui.add(
            TextEdit::singleline(&mut state.config_search)
                .desired_width(180.0)
                .hint_text("筛选配置项..."),
        );
    });
    ui.label(
        RichText::new("提示：保存时自动保留注释与密钥并生成 .bak；修改连接或模型后端后请重启核心生效。")
            .color(pal.muted)
            .size(11.5),
    );
    ui.add_space(8.0);
}

fn matches_filter(query: &str, hay: &str) -> bool {
    let q = query.trim().to_ascii_lowercase();
    q.is_empty() || hay.to_ascii_lowercase().contains(&q)
}

fn form_row(ui: &mut Ui, pal: &Palette, label: &str, hint: &str, add_contents: impl FnOnce(&mut Ui)) {
    ui.vertical(|ui| {
        ui.label(RichText::new(label).strong().size(12.5));
        if !hint.is_empty() {
            ui.label(RichText::new(hint).color(pal.muted).size(11.0));
        }
    });
    add_contents(ui);
    ui.end_row();
}

fn combo_field(ui: &mut Ui, id: &str, value: &mut String, options: &[(&str, &str)]) {
    let selected_label = options
        .iter()
        .find(|(v, _)| *v == value.as_str())
        .map(|(_, l)| *l)
        .unwrap_or(value.as_str());
    ComboBox::from_id_salt(id)
        .selected_text(selected_label)
        .width(240.0)
        .show_ui(ui, |ui| {
            for (val, label) in options {
                ui.selectable_value(value, (*val).to_string(), *label);
            }
        });
}

pub fn render_config_core(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ensure_config_loaded(worker, state);
    render_form_toolbar(
        ui,
        pal,
        "基础与连接",
        "常用运行模式、主人 QQ、OneBot v11 网关、官方 QQ Bot 与对话策略",
        worker,
        state,
    );
    if !state.config_content_ready {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("正在读取 config.yaml...").color(pal.muted));
        });
        return;
    }

    let q = state.config_search.clone();
    let f = &mut state.config_form;

    if matches_filter(&q, "运行模式 mode onebot official dual agent 主人 qq master 昵称") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("身份与运行模式").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_core_identity")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "运行模式", "onebot=本地QQNT / official=官方Bot / dual=双通道 / agent=独立智能体", |ui| {
                        combo_field(
                            ui,
                            "combo_bot_mode",
                            &mut f.bot_mode,
                            &[
                                ("onebot", "onebot（本地 QQNT / NapCat）"),
                                ("official", "official（官方 QQ Bot）"),
                                ("dual", "dual（双通道同时运行）"),
                                ("agent", "agent（独立自主智能体）"),
                            ],
                        );
                    });
                    form_row(ui, pal, "主人 QQ 号", "拥有管理员/主控权限的 QQ 号", |ui| {
                        ui.add(TextEdit::singleline(&mut f.bot_master_id).desired_width(240.0));
                    });
                    form_row(ui, pal, "机器人显示名", "留空时默认使用当前激活人设名", |ui| {
                        ui.add(TextEdit::singleline(&mut f.bot_name).desired_width(240.0));
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "onebot napcat ws websocket 端口 账号 重连") {
        card_frame(pal).show(ui, |ui| {
            ui.horizontal_wrapped(|ui| {
                ui.label(RichText::new("OneBot v11 / NapCat 网关").strong().size(14.5));
                badge(
                    ui,
                    if snap.core.napcat_open {
                        "当前在线"
                    } else {
                        "当前离线"
                    },
                    if snap.core.napcat_open {
                        pal.ok
                    } else {
                        pal.muted
                    },
                );
            });
            ui.separator();
            egui::Grid::new("cfg_core_onebot")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "启用 OneBot v11", "本地 QQNT / NapCat 通道开关", |ui| {
                        ui.checkbox(&mut f.onebot_enabled, "已启用");
                    });
                    form_row(ui, pal, "WebSocket 地址", "例如 ws://127.0.0.1:3001", |ui| {
                        ui.add(TextEdit::singleline(&mut f.onebot_ws_url).desired_width(280.0));
                    });
                    form_row(ui, pal, "激活账号 ID", "对应 onebot.accounts 下的账号名", |ui| {
                        ui.add(
                            TextEdit::singleline(&mut f.onebot_active_account).desired_width(200.0),
                        );
                    });
                    form_row(ui, pal, "断线重连间隔（秒）", "建议 3–15 秒", |ui| {
                        ui.add(
                            egui::DragValue::new(&mut f.onebot_reconnect_interval).range(1..=120),
                        );
                    });
                    form_row(ui, pal, "NapCat 路径", "可留空由管理器自动探测", |ui| {
                        ui.add(TextEdit::singleline(&mut f.onebot_napcat_path).desired_width(340.0));
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "official qq appid secret 官方") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("官方 QQ Bot（仅 official / dual 模式）").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_core_qq")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "QQ AppID", "官方机器人开放平台 AppID", |ui| {
                        ui.add(TextEdit::singleline(&mut f.qq_appid).desired_width(240.0));
                    });
                    form_row(ui, pal, "Secret 环境变量名", "密钥本身不在此界面显示以防泄露", |ui| {
                        ui.add(TextEdit::singleline(&mut f.qq_secret_env).desired_width(240.0));
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "对话 自主 记忆 动作 字数 积压 主动") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("对话、记忆与回复策略").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_core_chat")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "自主智能决策回复", "群聊无需 @ 由 AI 判断是否接话", |ui| {
                        ui.checkbox(&mut f.bot_autonomous_enabled, "已启用");
                    });
                    form_row(ui, pal, "空闲自主活动", "需同时开启自主回复才会生效", |ui| {
                        ui.checkbox(&mut f.bot_self_activity_enabled, "已启用");
                    });
                    form_row(ui, pal, "开启长期记忆", "保存聊天交互与人物关系记忆", |ui| {
                        ui.checkbox(&mut f.bot_memory_enabled, "已启用");
                    });
                    form_row(ui, pal, "允许动作描写", "控制回复中是否允许括号动作描写", |ui| {
                        ui.checkbox(&mut f.bot_enable_action_descriptions, "允许");
                    });
                    form_row(ui, pal, "单条回复字数软上限", "0 表示不限制", |ui| {
                        ui.add(egui::DragValue::new(&mut f.bot_reply_char_limit).range(0..=4000));
                    });
                    form_row(ui, pal, "最大回复长度", "超出后自动分段发送", |ui| {
                        ui.add(egui::DragValue::new(&mut f.bot_max_reply_length).range(100..=8000));
                    });
                    form_row(ui, pal, "消息积压中断合并阈值", "0 关闭；建议 3 条", |ui| {
                        ui.add(
                            egui::DragValue::new(&mut f.bot_backlog_interrupt_messages)
                                .range(0..=20),
                        );
                    });
                    form_row(ui, pal, "主动搭话每日上限", "防止过于频繁打扰群友", |ui| {
                        ui.add(egui::DragValue::new(&mut f.bot_proactive_daily_cap).range(0..=50));
                    });
                });
        });
    }
}

pub fn render_config_models(
    ui: &mut Ui,
    pal: &Palette,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ensure_config_loaded(worker, state);
    render_form_toolbar(
        ui,
        pal,
        "模型与后端",
        "统一管理主对话 AI 后端、Agy CLI 模型、Gemini Web Worker (MCP) 与备用接口",
        worker,
        state,
    );
    if !state.config_content_ready {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("正在读取 config.yaml...").color(pal.muted));
        });
        return;
    }

    let q = state.config_search.clone();
    let f = &mut state.config_form;

    if matches_filter(&q, "主后端 子代理 backend routing 路由") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("主对话与子代理后端").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_model_primary")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "主对话后端", "当前推荐 agy_cli 或 gemini_web_worker", |ui| {
                        combo_field(
                            ui,
                            "combo_main_backend",
                            &mut f.model_backend,
                            &[
                                ("agy_cli", "agy_cli（Antigravity CLI）"),
                                ("gemini_web_worker", "gemini_web_worker（gemini-web-mcp）"),
                                ("openai_compatible", "openai_compatible（OpenAI 兼容接口）"),
                                ("deepseek_harness", "deepseek_harness（DeepSeek SDK）"),
                                ("antigravity", "antigravity（旧版 LS 直连）"),
                            ],
                        );
                    });
                    form_row(ui, pal, "子代理 / 后台任务后端", "用于调研与长任务委派", |ui| {
                        combo_field(
                            ui,
                            "combo_agent_backend",
                            &mut f.agent_backend,
                            &[
                                ("gemini_web_worker", "gemini_web_worker（gemini-web-mcp）"),
                                ("agy_cli", "agy_cli（Antigravity CLI）"),
                                ("openai_compatible", "openai_compatible"),
                                ("deepseek_harness", "deepseek_harness"),
                                ("antigravity", "antigravity"),
                            ],
                        );
                    });
                    form_row(ui, pal, "启用智能模型路由", "按任务复杂度自动分流模型档位", |ui| {
                        ui.checkbox(&mut f.model_routing_enabled, "已启用");
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "agy cli 模型 effort 思考强度 沙箱 sandbox transport") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("Agy CLI 配置").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_model_agy")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "默认模型 ID", "可从内置 23 个模型中点选或直接输入", |ui| {
                        ui.horizontal_wrapped(|ui| {
                            ui.add(TextEdit::singleline(&mut f.agy_cli_model).desired_width(220.0));
                            ComboBox::from_id_salt("combo_agy_model_pick")
                                .selected_text("选择模型")
                                .width(180.0)
                                .show_ui(ui, |ui| {
                                    for (id, label) in builtin_model_ids() {
                                        ui.selectable_value(
                                            &mut f.agy_cli_model,
                                            id.clone(),
                                            format!("{label} ({id})"),
                                        );
                                    }
                                });
                        });
                    });
                    form_row(ui, pal, "推理强度 (effort)", "影响思考深度与响应延迟", |ui| {
                        combo_field(
                            ui,
                            "combo_agy_effort",
                            &mut f.agy_cli_effort,
                            &[
                                ("low", "low（最快）"),
                                ("medium", "medium（均衡）"),
                                ("high", "high（更强）"),
                                ("xhigh", "xhigh（极限）"),
                            ],
                        );
                    });
                    form_row(ui, pal, "私聊执行模式", "默认无限制（自动放行全部工具与 MCP）", |ui| {
                        combo_field(
                            ui,
                            "combo_agy_exec",
                            &mut f.agy_cli_execution_mode,
                            &[
                                ("unrestricted", "unrestricted（无限制 · 默认）"),
                                ("auto", "auto"),
                                ("accept-edits", "accept-edits"),
                                ("plan", "plan（只读）"),
                            ],
                        );
                    });
                    form_row(ui, pal, "群聊执行模式", "默认无限制；如需隔离可选 plan", |ui| {
                        combo_field(
                            ui,
                            "combo_agy_group_exec",
                            &mut f.agy_cli_group_execution_mode,
                            &[
                                ("unrestricted", "unrestricted（无限制 · 默认）"),
                                ("auto", "auto"),
                                ("accept-edits", "accept-edits"),
                                ("plan", "plan（只读）"),
                            ],
                        );
                    });
                    form_row(ui, pal, "无限制跳过权限确认", "启用 --dangerously-skip-permissions 防止新装 MCP 被拒", |ui| {
                        ui.checkbox(&mut f.agy_cli_allow_dangerous_skip_permissions, "已开启（默认）");
                    });
                    form_row(ui, pal, "群聊沙箱隔离", "仅在受限模式下建议开启", |ui| {
                        ui.checkbox(&mut f.agy_cli_group_sandbox, "已隔离");
                    });
                    form_row(ui, pal, "传输协议", "stream-json 支持低延迟流式输出", |ui| {
                        combo_field(
                            ui,
                            "combo_agy_transport",
                            &mut f.agy_cli_transport,
                            &[
                                ("stream-json", "stream-json（推荐）"),
                                ("json", "json"),
                            ],
                        );
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "gemini web mcp worker 网页") {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("Gemini Web Worker (gemini-web-mcp)").strong().size(14.5));
            ui.separator();
            egui::Grid::new("cfg_model_webworker")
                .num_columns(2)
                .spacing([20.0, 10.0])
                .show(ui, |ui| {
                    form_row(ui, pal, "启用 gemini-web-mcp", "统一网页端调研、写作与生图/视频", |ui| {
                        ui.checkbox(&mut f.web_worker_enabled, "已启用");
                    });
                    form_row(ui, pal, "Worker 默认模型", "用于 /worker 与子代理调用", |ui| {
                        combo_field(
                            ui,
                            "combo_ww_model",
                            &mut f.web_worker_model,
                            &[
                                ("auto", "auto"),
                                ("pro", "pro"),
                                ("flash", "flash"),
                                ("thinking", "thinking"),
                                ("neon", "neon"),
                                ("helium", "helium"),
                            ],
                        );
                    });
                    form_row(ui, pal, "媒体网页任务模型", "对应 media.gemini_web.model", |ui| {
                        combo_field(
                            ui,
                            "combo_media_gw_model",
                            &mut f.media_gemini_web_model,
                            &[
                                ("auto", "auto"),
                                ("pro", "pro"),
                                ("flash", "flash"),
                                ("thinking", "thinking"),
                                ("neon", "neon"),
                                ("helium", "helium"),
                            ],
                        );
                    });
                });
        });
        ui.add_space(10.0);
    }

    if matches_filter(&q, "openai deepseek antigravity 备用 兼容") {
        card_frame(pal).show(ui, |ui| {
            ui.collapsing("备用后端：OpenAI 兼容 / DeepSeek Harness / Antigravity LS", |ui| {
                egui::Grid::new("cfg_model_extra")
                    .num_columns(2)
                    .spacing([20.0, 8.0])
                    .show(ui, |ui| {
                        form_row(ui, pal, "OpenAI 兼容接口", "API Key 通过环境变量配置", |ui| {
                            ui.checkbox(&mut f.openai_enabled, "启用");
                        });
                        form_row(ui, pal, "OpenAI Base URL", "", |ui| {
                            ui.add(TextEdit::singleline(&mut f.openai_base_url).desired_width(300.0));
                        });
                        form_row(ui, pal, "OpenAI 模型名", "", |ui| {
                            ui.add(TextEdit::singleline(&mut f.openai_model).desired_width(220.0));
                        });
                        form_row(ui, pal, "DeepSeek Harness", "需要 DEEPSEEK_API_KEY", |ui| {
                            ui.checkbox(&mut f.dsh_enabled, "启用");
                        });
                        form_row(ui, pal, "DeepSeek 模型名", "", |ui| {
                            ui.add(TextEdit::singleline(&mut f.dsh_model).desired_width(220.0));
                        });
                        form_row(ui, pal, "Antigravity 默认模型", "旧版 LS 直连后端", |ui| {
                            ui.add(TextEdit::singleline(&mut f.ag_default_model).desired_width(220.0));
                        });
                        form_row(ui, pal, "Antigravity 子代理模型", "", |ui| {
                            ui.add(TextEdit::singleline(&mut f.ag_subagent_model).desired_width(220.0));
                        });
                        form_row(ui, pal, "Antigravity LS 地址", "留空自动发现", |ui| {
                            ui.add(TextEdit::singleline(&mut f.ag_ls_address).desired_width(260.0));
                        });
                    });
            });
        });
    }
}

pub fn render_config_modules(
    ui: &mut Ui,
    pal: &Palette,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ensure_config_loaded(worker, state);
    render_form_toolbar(
        ui,
        pal,
        "功能模块",
        "按功能开关与常用参数管理记忆、媒体、语音、直播、VTuber、智能体与沙箱",
        worker,
        state,
    );
    if !state.config_content_ready {
        card_frame(pal).show(ui, |ui| {
            ui.label(RichText::new("正在读取 config.yaml...").color(pal.muted));
        });
        return;
    }

    let q = state.config_search.clone();
    let f = &mut state.config_form;

    ui.columns(2, |cols| {
        if matches_filter(&q, "记忆 memory_v2 群管 group_ops 插件 plugins 情感 emotion") {
            card_frame(pal).show(&mut cols[0], |ui| {
                ui.label(RichText::new("记忆、群管与插件").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.memory_v2_enabled, "混合记忆 v2 (memory_v2)");
                ui.checkbox(&mut f.group_ops_enabled, "群聊管理插件 (group_ops)");
                ui.checkbox(&mut f.plugins_enabled, "扩展插件系统 (plugins)");
                ui.checkbox(&mut f.emotion_enabled, "本地情感分析 (emotion)");
            });
            cols[0].add_space(10.0);
        }

        if matches_filter(&q, "媒体 media 图片 视频 表情包 stickers") {
            card_frame(pal).show(&mut cols[0], |ui| {
                ui.label(RichText::new("媒体与表情包").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.media_enabled, "启用媒体处理总开关");
                ui.checkbox(&mut f.media_image_enabled, "允许发送/识别图片");
                ui.checkbox(&mut f.media_video_enabled, "允许发送视频");
                ui.checkbox(&mut f.media_video_generation_enabled, "允许网页端生成视频");
                ui.checkbox(&mut f.stickers_enabled, "启用表情包发送 (stickers)");
            });
            cols[0].add_space(10.0);
        }

        if matches_filter(&q, "agent 智能体 沙箱 sandbox") {
            card_frame(pal).show(&mut cols[0], |ui| {
                ui.label(RichText::new("自主智能体与沙箱").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.agent_enabled, "启用独立自主智能体 (agent)");
                ui.checkbox(&mut f.agent_autonomous_model_enabled, "允许智能体自主调模型决策");
                ui.checkbox(&mut f.sandbox_enabled, "启用活动沙箱 (sandbox)");
                ui.horizontal(|ui| {
                    ui.label("沙箱模式");
                    combo_field(
                        ui,
                        "combo_sandbox_mode",
                        &mut f.sandbox_mode,
                        &[
                            ("background", "background（后台）"),
                            ("foreground", "foreground（前台）"),
                            ("disabled", "disabled（禁用）"),
                        ],
                    );
                });
            });
        }

        if matches_filter(&q, "语音 voice tts endpoint") {
            card_frame(pal).show(&mut cols[1], |ui| {
                ui.label(RichText::new("语音合成 (TTS)").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.voice_enabled, "启用语音合成 (voice)");
                ui.horizontal(|ui| {
                    ui.label("提供方");
                    ui.add(TextEdit::singleline(&mut f.voice_provider).desired_width(180.0));
                });
                ui.horizontal(|ui| {
                    ui.label("地址");
                    ui.add(TextEdit::singleline(&mut f.voice_endpoint).desired_width(220.0));
                });
            });
            cols[1].add_space(10.0);
        }

        if matches_filter(&q, "bilibili b站 直播 room_id") {
            card_frame(pal).show(&mut cols[1], |ui| {
                ui.label(RichText::new("B站直播运营 (bilibili)").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.bilibili_enabled, "启用 B站直播模块");
                ui.horizontal(|ui| {
                    ui.label("直播间号");
                    ui.add(egui::DragValue::new(&mut f.bilibili_room_id).range(0..=999_999_999));
                });
                ui.checkbox(&mut f.bilibili_auto_listen, "启动时自动监听弹幕");
                ui.checkbox(&mut f.bilibili_auto_reply, "允许自动回复弹幕");
            });
            cols[1].add_space(10.0);
        }

        if matches_filter(&q, "vtuber live2d host port") {
            card_frame(pal).show(&mut cols[1], |ui| {
                ui.label(RichText::new("Live2D VTuber 覆盖层").strong().size(14.5));
                ui.separator();
                ui.checkbox(&mut f.vtuber_enabled, "启用 VTuber 服务");
                ui.horizontal(|ui| {
                    ui.label("监听地址");
                    ui.add(TextEdit::singleline(&mut f.vtuber_host).desired_width(140.0));
                    ui.label("端口");
                    ui.add(egui::DragValue::new(&mut f.vtuber_port).range(1..=65535));
                });
            });
        }
    });
}
