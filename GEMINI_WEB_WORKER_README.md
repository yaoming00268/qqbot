# Gemini Web Worker 集成指南 (`gemini-web-mcp` -> QQBot v6.0)

已将 `gemini-web-worker`（本地 Rust + 内置 Edge WebView2 `gemini-web-mcp.exe` 桥接方案）的核心能力与操作规范移植到 QQBot，覆盖四个入口：**原生 Rust 核心库**、**`qqbot_cli.exe` 命令行**、**QQ 内置 `/worker` 插件**，以及 **可切换主对话后端 `gemini_web_worker`**。

## 核心使用规范

1. **先拆分再派发**：复杂任务先拆解为带 `subtask_id` / `depends_on` 的 DAG 子任务；`qqbot_cli web-worker batch` 与 `GeminiWebWorkerBridge.batch_dispatch()` 均在派发前执行本地 DAG 缺依赖与环检测。
2. **上下文保留 vs 防崩溃删除**：
   - 单次任务默认 `keep_context: false` -> 成果先本地落盘（SHA-256 校验），随即自动删除远端对话释放槽位防崩。
   - 需要多轮追问时传入 `--keep` / `keep_context: true`，后续用 `send` 沿原 `conv_id` 追问；完成后切回 `drop` 或执行 `delete`。
   - 作为 QQ 主后端（`model_backend.backend: gemini_web_worker`）时，每个 QQ 会话自动维持 `keep_context: true`，在 `reset_session()` / `reset_all_sessions()` 时自动触发远端删除。
3. **类人类输入**：默认 `humanize_mode: light`、`typing_preset: natural`，自动保护代码块、行内代码与 URL，并模拟中文 IME 分词与贝塞尔光标轨迹。
4. **长输出走 Google Drive**：`drive_output: auto|force` 会自动注入 `[GWM-<subtask_id>]` 标记，配合 `drive-collect` / `/worker drive` 通过 `gdrive` CLI（只读）或内置 WebView2 会话回收。
5. **登录与验证码**：返回 `login_required` / `challenge_required` 时执行 `qqbot_cli web-worker open __login__` 或 QQ 指令 `/worker login`，由用户在宿主机内置 WebView2 窗口中手动完成。

## 四种调用方式

### 1. QQ 群 / 私聊内置指令（主后端仍可保持 `antigravity`）
```text
/worker status
/worker login
/worker ask [--mode task|agent|pro|flash|thinking|deep_research|canvas] [--keep] [--drive auto|force|off] <任务内容>
/worker send <conv_id> <追问内容>
/worker list
/worker policy <conv_id> <keep|drop>
/worker del <conv_id>
/worker drive <GWM-标签|Drive链接|file_id>
```
群聊中变更与派发类指令默认仅限管理员/主人（可在 `config.yaml` 设置 `gemini_web_worker.admin_only_in_group: false` 放宽）。

### 2. 原生 Rust CLI（低延迟）
```powershell
.\target\release\qqbot_cli.exe web-worker status
.\target\release\qqbot_cli.exe web-worker preview --prompt "整理架构对比" --humanize light --typing natural
.\target\release\qqbot_cli.exe web-worker submit --title "调研A" --prompt "对比方案A与B" --mode task --wait
.\target\release\qqbot_cli.exe web-worker batch --file subtasks.json --wait
.\target\release\qqbot_cli.exe web-worker send <conv_id> --prompt "展开容错方案" --wait
.\target\release\qqbot_cli.exe web-worker policy <conv_id> --keep false
.\target\release\qqbot_cli.exe web-worker delete <conv_id>
.\target\release\qqbot_cli.exe web-worker drive-collect --tag GWM-<subtask_id> --format md
.\target\release\qqbot_cli.exe web-worker open __login__
```

### 3. 主模型后端 / 配置项（`config.yaml`）
```yaml
model_backend:
  backend: gemini_web_worker  # 可选；保留 antigravity 也可单独使用 /worker 插件

gemini_web_worker:
  enabled: true
  binary_path: ""             # 留空自动探测 GEMINI_WEB_MCP_BIN / skill bin-path.txt / %LOCALAPPDATA% / PATH
  data_dir: ""                # 留空跟随 GWM_DATA_DIR 或 %LOCALAPPDATA%\gemini-web-mcp
  auto_start_daemon: true
  default_task_mode: task
  default_humanize_mode: light
  default_typing_preset: natural
  default_keep_context: false
  default_auto_delete_on_collect: true
  default_drive_output: auto
  drive_export_format: md
  max_concurrency: 3
  admin_only_in_group: true
```

### 4. Studio 桌面宿主 IPC 与低延迟 CLI/MCP 架构
- **对话直走 CLI/TCP，GUI 仅作后期检测与体检**：主回复投递与指令控制走 `qqbot_cli.exe` / `qqbot-mcp` 本地回环 TCP（无 GUI 依赖、无额外 Python 冷启动）。
- **已共享反重力安装的 `gemini-web-mcp` 与新增 `qqbot` MCP**：已在 `~/.gemini/config/mcp_config.json` 注册：
  - `qqbot`：`<QQBOT_ROOT>\target\release\qqbot_cli.exe mcp --home <QQBOT_ROOT>`（提供 `qqbot_status` / `qqbot_doctor` / `qqbot_models` / `qqbot_reply` / `qqbot_webchat_cmd` / `qqbot_cli_call` / `qqbot_logs` / `qqbot_hygiene` / `qqbot_worker_delegate`）
  - `gemini-web-mcp`：`<GEMINI_WEB_MCP_DIR>\target\release\gemini-web-mcp.exe mcp`（与反重力共用同一二进制、守护与 WebView2 会话，零重复打包）。
- **实时模型列表**：`qqbot_models` 通过 `AntigravityClient.list_live_models()` 动态读取 `GetCascadeModelConfigData`（含最新的 `Gemini Neon` / `Carbon` / `Helium` / `Hydrogen` / `Orchestrator` / `Claude Opus 5.5` / `Claude Sonnet 5.5` 共 23 项）；Studio `<datalist id="ag-model-options">` 已同步更新。
- **Studio IPC**：`qqbot_studio.exe` 内置 `web_worker` 原生 IPC（`status` / `preview` / `list` / `submit` / `batch` / `followup` / `policy` / `collect` / `delete` / `focus` / `probe` / `drive_list` / `drive_collect` / `show` / `hide` / `shutdown`）。
