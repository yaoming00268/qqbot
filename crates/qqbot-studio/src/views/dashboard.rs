//! Dashboard overview tab (KPI cards, OneBot/backend status, quick actions).

use crate::backend::{BackendWorker, DashboardSnapshot, WorkerCmd};
use crate::theme::{badge, card_frame, kpi_card, Palette};
use egui::{RichText, Ui};
use std::path::Path;

use super::{flag_row, format_duration, truncate_chars, NavPage, ViewState};

pub fn render_dashboard(
    ui: &mut Ui,
    pal: &Palette,
    snap: &DashboardSnapshot,
    worker: &BackendWorker,
    state: &mut ViewState,
) {
    ui.horizontal_wrapped(|ui| {
        ui.heading("概览总控");
        ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
            let busy = state.core_action_busy.is_some();
            if ui.button("立即刷新").clicked() {
                worker.send(WorkerCmd::Refresh);
            }
            if snap.core.running {
                if ui.add_enabled(!busy, egui::Button::new("重启核心")).clicked() {
                    state.core_action_busy = Some("正在重启核心...".to_string());
                    worker.send(WorkerCmd::RestartCore);
                }
                if ui
                    .add_enabled(
                        !busy,
                        egui::Button::new(RichText::new("停止核心").color(pal.danger)),
                    )
                    .clicked()
                {
                    state.core_action_busy = Some("正在停止核心...".to_string());
                    worker.send(WorkerCmd::StopCore);
                }
            } else if ui
                .add_enabled(
                    !busy,
                    egui::Button::new(RichText::new("启动核心").color(pal.ok)),
                )
                .clicked()
            {
                state.core_action_busy = Some("正在启动核心...".to_string());
                worker.send(WorkerCmd::StartCore);
            }
        });
    });
    ui.add_space(6.0);

    // KPI Row (4 equal columns)
    ui.columns(4, |cols| {
        let core_val = if snap.core.running {
            format!("运行中 (PID {})", snap.core.pid.unwrap_or(0))
        } else {
            "已停止".to_string()
        };
        let core_sub = if let Some(port) = snap.core.control_port {
            let mut parts = vec![format!("{} · :{port}", snap.core.runtime)];
            if let Some(up) = snap.core.uptime_secs {
                parts.push(format!("在线 {}", format_duration(up)));
            }
            if let Some(wpid) = snap.core.worker_pid {
                parts.push(format!("Worker {wpid}"));
            }
            if let Some(ws) = &snap.core.worker_state {
                parts.push(ws.clone());
            }
            if let Some(r) = snap.core.worker_restarts {
                if r > 0 {
                    parts.push(format!("重启 {r}次"));
                }
            }
            if let Some(le) = &snap.core.last_exit {
                parts.push(format!("上次退出: {}", truncate_chars(le, 28)));
            }
            parts.join(" · ")
        } else {
            format!("运行时: {}", snap.core.runtime)
        };
        kpi_card(
            &mut cols[0],
            pal,
            "核心进程",
            &core_val,
            &core_sub,
            if snap.core.running { pal.ok } else { pal.muted },
        );

        let backend_sub = format!(
            "模式: {} · OneBot WS :{} ({})",
            snap.config.bot_mode,
            snap.core.ws_port,
            if snap.core.napcat_open {
                "在线"
            } else {
                "离线"
            }
        );
        kpi_card(
            &mut cols[1],
            pal,
            "模型后端",
            &snap.config.model_backend,
            &backend_sub,
            pal.accent,
        );

        let db_ok = snap.doctor.db_errors == 0;
        kpi_card(
            &mut cols[2],
            pal,
            "SQLite WAL 存储",
            &format!("{} 个数据库", snap.databases.len()),
            if db_ok {
                "完整性校验全部正常"
            } else {
                "检测到数据库异常"
            },
            if db_ok { pal.ok } else { pal.danger },
        );

        let issue_count = snap.config_issues.len();
        let fault_color = if snap.faults.access_violations > 0 || snap.doctor.config_errors > 0 {
            pal.danger
        } else if issue_count > 0 || snap.faults.runtime_error_count > 0 {
            pal.warn
        } else {
            pal.ok
        };
        kpi_card(
            &mut cols[3],
            pal,
            "健康告警",
            &format!("{issue_count} 配置 / {} 错误", snap.faults.runtime_error_count),
            &format!(
                "崩溃 {} · 警告 {} · 过期锁 {}",
                snap.faults.access_violations, snap.faults.runtime_warning_count, snap.doctor.stale_locks
            ),
            fault_color,
        );
    });

    ui.add_space(12.0);

    // Config health issues
    card_frame(pal).show(ui, |ui| {
        ui.horizontal(|ui| {
            ui.label(RichText::new("配置健康检查").strong().size(15.0));
            ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                if ui.small_button("打开配置编辑").clicked() {
                    state.page = NavPage::ConfigCore;
                    if !state.config_loaded {
                        state.config_loaded = true;
                        worker.send(WorkerCmd::LoadConfigText);
                    }
                }
            });
        });
        ui.separator();
        if let Some(err) = &snap.config_error {
            ui.label(RichText::new(format!("配置读取失败: {err}")).color(pal.danger));
        } else if snap.config_issues.is_empty() {
            ui.label(RichText::new("未发现配置问题，所有关键参数校验通过。").color(pal.ok));
        } else {
            for issue in &snap.config_issues {
                ui.horizontal_wrapped(|ui| {
                    let col = if issue.severity.eq_ignore_ascii_case("error") {
                        pal.danger
                    } else {
                        pal.warn
                    };
                    badge(ui, &issue.severity.to_uppercase(), col);
                    ui.label(RichText::new(&issue.code).monospace().strong());
                    ui.label(&issue.message);
                });
            }
        }
    });

    ui.add_space(10.0);

    // Feature Status & Locks
    ui.columns(2, |cols| {
        card_frame(pal).show(&mut cols[0], |ui| {
            ui.label(RichText::new("模块开关快照").strong().size(15.0));
            ui.separator();
            egui::Grid::new("mod_flags_grid")
                .num_columns(2)
                .spacing([20.0, 6.0])
                .show(ui, |ui| {
                    flag_row(ui, pal, "记忆系统 (memory_enabled)", snap.config.memory_enabled);
                    flag_row(ui, pal, "混合记忆 v2 (memory_v2)", snap.config.memory_v2_enabled);
                    flag_row(ui, pal, "语音合成 (voice)", snap.config.voice_enabled);
                    flag_row(ui, pal, "B站直播运营 (bilibili)", snap.config.bilibili_enabled);
                    flag_row(ui, pal, "Live2D VTuber", snap.config.vtuber_enabled);
                    flag_row(ui, pal, "自主智能体 (agent)", snap.config.agent_enabled);
                    flag_row(ui, pal, "OneBot v11 网关", snap.config.onebot_enabled);
                });
        });

        card_frame(pal).show(&mut cols[1], |ui| {
            ui.horizontal(|ui| {
                ui.label(RichText::new("锁文件与运行时卫生").strong().size(15.0));
                ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                    if ui.small_button("清理过期锁").clicked() {
                        worker.send(WorkerCmd::CleanStaleLocks);
                    }
                });
            });
            ui.separator();
            if snap.locks.is_empty() {
                ui.label(RichText::new("当前无活跃或残留的锁文件。").color(pal.muted));
            } else {
                for lock in &snap.locks {
                    ui.horizontal_wrapped(|ui| {
                        let (label, col) = if lock.stale {
                            ("过期", pal.warn)
                        } else if lock.owner_alive {
                            ("活跃", pal.ok)
                        } else {
                            ("空闲", pal.muted)
                        };
                        badge(ui, label, col);
                        ui.label(
                            RichText::new(format!(
                                "{} (PID {:?})",
                                Path::new(&lock.path)
                                    .file_name()
                                    .and_then(|n| n.to_str())
                                    .unwrap_or(&lock.path),
                                lock.owner_pid
                            ))
                            .monospace(),
                        );
                    });
                }
            }
            ui.add_space(8.0);
            ui.label(
                RichText::new(format!(
                    "日志目录占用: {:.2} MB · 可回收历史包: {:.2} MB",
                    snap.hygiene.logs_mb, snap.hygiene.reclaimable_release_mb
                ))
                .color(pal.muted)
                .size(12.0),
            );
        });
    });

    ui.add_space(10.0);
    card_frame(pal).show(ui, |ui| {
        ui.horizontal_wrapped(|ui| {
            ui.label(RichText::new("当前人设快速切换").strong().size(14.5));
            let active_label = if snap.personas.active.is_empty() {
                "未设置"
            } else {
                &snap.personas.active
            };
            badge(ui, active_label, pal.accent);
        });
        ui.separator();
        if snap.personas.presets.is_empty() {
            ui.label(RichText::new("未在 personas.yaml 中检测到预设。").color(pal.muted));
        } else {
            ui.horizontal_wrapped(|ui| {
                for p in &snap.personas.presets {
                    let btn = egui::Button::new(
                        RichText::new(if p.active {
                            format!("当前 · {}", p.name)
                        } else {
                            p.name.clone()
                        })
                        .size(13.0),
                    )
                    .selected(p.active);
                    if ui.add(btn).clicked() && !p.active {
                        worker.send(WorkerCmd::SwitchPersona(p.name.clone()));
                    }
                }
            });
        }
    });
}
