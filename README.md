# QQBot v6.0.0 (`qqbot-rs 6.0`)

**原生 Rust 桌面控制台与守护核 × 多后端 AI 代理 × 跨平台持续角色与 B 站运营运行时**

> **纯源码仓库声明**：本仓库仅包含 Rust/Python 源码、界面、构建与验证脚本、测试以及空白配置模板。**不包含**任何个人账号配置（`config.yaml` / `personas.yaml`）、聊天记忆、SQLite 数据库、Cookie、模型权重、第三方运行时、EXE 或便携压缩包。

---

## 一、架构总览

QQBot v6.0.0 采用 **Rust 4-Crate Workspace + Python 运行时 + 外置 MCP 生态** 的分层架构，彻底移除了旧版 Python/PySide6/pywebview/WebView2 桌面控制台依赖，将进程守护、配置原子编辑、CLI/MCP 低延迟控制面与桌面 GUI 收敛为轻量原生二进制。

```mermaid
flowchart TB
    User["QQ / OneBot v11 (NapCat)<br/>官方 Bot (qq-botpy) / 独立 Actor"] --> Core["QQBot.exe (Python 核心运行时)"]
    Studio["qqbot_studio.exe (Rust eframe/egui 原生控制台)"] -->|认证控制面 / SQLite WAL 只读预览| Daemon["qqbot_core.exe (Rust 守护核)"]
    Daemon -->|监管 & 健康探针| Core
    Core --> CLI["QQBotCLI.exe / QQBotMCP.exe (低延迟 Rust CLI / MCP)"]
    Core --> Backends["多后端 AI 调度层"]
    Backends --> AgyCLI["agy_cli (Antigravity CLI · Warm Stream)"]
    Backends --> AgyLS["antigravity (本地 LS 实时发现)"]
    Backends --> GWM["gemini_web_worker (共享 gemini-web-mcp)"]
    Backends --> DSH["deepseek_harness / openai_compatible"]
    CLI --> MCP["受信任 MCP 自由调用<br/>qqbot / gemini-web-mcp / bilibili-mcp / gflow"]
    Core --> SubSys["Memory V3 · 语音/唱歌 · VTuber/OBS · B 站运营"]
```

| 组件 | 路径 / 二进制 | 职责 |
| --- | --- | --- |
| `qqbot-core` | `crates/qqbot-core/` | 共享 Rust 核心库：配置缓存、YAML 原子编辑与 `.bak` 恢复、Doctor/Hygiene、SQLite WAL 只读体检、进程守护、OneBot/HTTP 网络、`gemini-web-mcp` 桥接 |
| `qqbot-daemon` | `crates/qqbot-daemon/` → `qqbot_core.exe` | 原生守护核、本地回环认证控制面、`--supervise` 与 `--self-test` |
| `qqbot-studio` | `crates/qqbot-studio/` → `qqbot_studio.exe` | 纯原生 `eframe`/`egui` 桌面控制台（深浅主题、强调色、HiDPI、配置/人设编辑、实时日志、维护诊断、核心启停，零 WebView2 依赖） |
| `qqbot_cli` | `src/rust_cli/` → `QQBotCLI.exe` | 低延迟原生 CLI 与 stdio MCP 服务（含 `web-worker`、`reply`、`deliver`、`status`、`doctor` 等） |
| Python Core | `src/` → `QQBot.exe` / `QQBotMCP.exe` | 消息路由、主代理编排、Memory V3、语音/唱歌、Live2D/OBS、B 站适配与媒体流水线 |

---

## 二、核心特性

### 1. 纯原生 Rust 桌面控制台与守护核
- 单文件原生 GUI `qqbot_studio.exe`，告别 PySide6 / pywebview / WebView2 崩溃与臃肿。
- 内置总览仪表盘、配置与人设 YAML 原子编辑（带校验与 `.bak` 一键恢复）、实时日志筛选、SQLite WAL 预览、Doctor/Hygiene 诊断与 `qqbot_core.exe` 一键启停。
- 外观偏好（深色/浅色主题、强调色、界面缩放与刷新周期）独立保存于 `data/studio/appearance.json`。

### 2. 多后端 AI 与 `agy_cli` 实时路由
- 支持 `agy_cli`、`antigravity`、`gemini_web_worker`、`deepseek_harness`、`openai_compatible` 与 `web_gemini_manual` 自由切换。
- **`agy_cli` 后端**：直接调用本地 Antigravity CLI（`agy.exe`），支持实时模型与思考强度（effort）路由、持久化 `stream-json` 预热会话池（按权限签名安全隔离，切换主人/普通群友自动轮换进程）、Slash Skill 展开，以及错误帧自动清理与迟到 `conversation_id` 持久化。
- **确定性快速命令直出**：`/help`、`/status`、`/skills`、`/tasks` 等只读命令直接格式化返回，大幅降低首字延迟。

### 3. Gemini Web Worker 集成（共享 `gemini-web-mcp`）
- 与独立安装的 `gemini-web-mcp` 共用同一二进制与 WebView2 会话，零重复打包。
- 支持 DAG 依赖检查与批量并发派发、类人类输入节奏（保护代码块/URL）、`keep_context` 上下文保留 vs 采集后自动删除远端对话防崩、Google Drive 长输出回收（`[GWM-<subtask_id>]`）。
- 完整支持 QQ `/worker` 指令、`qqbot_cli web-worker` 命令以及可切换的 `gemini_web_worker` 主后端。详见 [GEMINI_WEB_WORKER_README.md](GEMINI_WEB_WORKER_README.md)。

### 4. Memory Engine V3 与弹性投递守卫
- **确定性写入防火墙**（`src/memory_guard.py`）：拦截 API Key、私钥、密码、隐私信息及控制标记/报错回音，按信任等级（`master > studio_edit > user_explicit > archive_extract > webchat_auto > ambient`）防覆盖。
- **遗忘墓碑、Wiki 知识卡片与 5 通道召回**：支持 `forget_with_tombstone` 防复活、结构化 Wiki 审核/回滚/导出及四阶段睡眠巩固。
- **智能出站与 DLQ**（`src/delivery_guard.py` / `src/messaging.py`）：按分句边界智能拆分气泡（保护数字/单词/URL/中文标点），统一清理隐形字符与泄漏思考标签；发送失败自动进入 `delivery_dlq`，下次交互秒级补报。

### 5. B 站运营与直播工作室
- 支持 Live2D（内置 Hiyori 示例及许可）与 OBS 场景/浏览器源联动、TTS 流式口型、歌曲表演与弹幕事件。
- B 站投稿与互动增强：自动授权媒体缓存目录（`data/cache/media`）、无后缀 QQ 接收文件（`name="file"`）魔数/同尺寸匹配补全后缀、动态 `dyn_id_str` 精确回执解析、预提交阶段 HTTP 403/406/412（如 `code=601` / `v_voucher`）精准归类为 `failed`（绝不泄露 Cookie 或签名 URL）。
- 原生扩展接口涵盖动态列表/发布/删除、稿件列表/删除、私信会话/发送、视频弹幕、分享与评论删除。
- 可选搭配独立 Rust + 内嵌 WebView2 伴生服务 **`bilibili-mcp`**（通过 MCP 工具接入）处理浏览器态交互与风控验证；遇登录/验证码会直接弹窗提示人工处理，绝不绕过安全验证。详见 [BROADCAST_README.md](BROADCAST_README.md) 与 [VTUBER_README.md](VTUBER_README.md)。

### 6. 语音、唱歌与声音训练
- 接入 VoiceStudio / GPT-SoVITS 轻量流式服务，支持日语读音覆写（如 `お兄様 → おにいさま`）、完整假名化与真实腾讯 SILK 转码，发送 QQ `record` 语音后立即返回回执与时长持久化。
- 支持原唱翻唱、伴奏创唱、降噪分轨缓存以及基于标注语料的双阶段 GPT/SoVITS 微调。详见 [VOICE_README.md](VOICE_README.md)、[SINGING_README.md](SINGING_README.md) 与 [VOICE_TRAINING_README.md](VOICE_TRAINING_README.md)。

### 7. 双通道 QQ 与群运营自动化
- 同时支持 **OneBot v11 / NapCatQQ / LLOneBot** 本地小号与腾讯官方 **`qq-botpy 1.2+`**，亦可作为独立 `agent` 运行时脱离 QQ 存在。
- 支持无空格斜杠命令 + CQ 图片（如 `/generate-image[CQ:image,...]`）、多对话人设绑定与共享上下文代理（独立/合并/跟随）。
- 内置 `group_ops` 插件（`/打卡`、`/活跃榜`、`/运营日报`、`/欢迎语`、入群迎新）与双语命令体系。

---

## 三、快速开始

### 方式 A：Windows x64 便携包（推荐）
1. 前往 [GitHub Releases](https://github.com/yaoming00268/qqbot/releases) 下载 `QQBot-v6.0.0-win-x64.zip` 与同名的 `.sha256` 校验文件。
2. 校验完整性并解压到可写目录（确保 5 个 EXE 与 `_internal/` 位于同一目录）：
   ```powershell
   Get-FileHash .\QQBot-v6.0.0-win-x64.zip -Algorithm SHA256
   ```
3. 双击 `run_gui.bat` 打开原生 Rust 控制台（首次运行会在 `data/` 下生成默认 `config.yaml`，不依赖 Python 或 Edge WebView2 Runtime）。
4. 复用已有数据时，先设置 `$env:QQBOT_HOME = 'D:\MyQQBotData'` 再运行启动脚本。详情见 [便携包使用说明](src/build_support/PORTABLE_README.md)。

### 方式 B：从源码运行与构建 Rust 工作区
需要 Python 3.11/3.12（Windows 建议）与 Rust stable 工具链（Windows 需 MSVC Build Tools）。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev,desktop,voice,broadcast]"
cargo build --release --workspace --locked
Copy-Item config.yaml.example config.yaml
# 按需编辑 config.yaml（不要提交到 Git）
$env:QQBOT_USE_SOURCE = "1"
.\run.bat         # 启动核心
.\run_gui.bat     # 启动原生 Rust 控制台
```

### 方式 C：Docker 部署（Linux / 服务器）
```bash
cp config.yaml.example config.yaml
docker compose up -d --build
```

---

## 四、权限与安全边界

| 调用上下文 | 已安装 MCP 权限 | 终端 / 本地文件修改 |
| --- | --- | --- |
| 主人 / 私聊 / 受信任后台维护 | `allow_all_mcps_for_trusted: true` 时自由调用已安装 MCP（`qqbot`、`gemini-web-mcp`、`bilibili-mcp`、`gflow` 等） | 遵循 `agy_cli.execution_mode` 配置 |
| 群聊普通成员 | 仅限 `group_allowed_mcps` 白名单（默认 `["qqbot", "gemini-web-mcp"]`） | 严格禁用 `command(*)` 与任意文件编辑，默认 `plan` 只读 + `--sandbox` |

---

## 五、项目结构

```text
qqbot/
├── Cargo.toml                 # Rust 4-Crate Workspace (v6.0.0)
├── crates/
│   ├── qqbot-core/            # 共享 Rust 核心库（配置/YAML/Doctor/Hygiene/SQLite/网络/WebWorker）
│   ├── qqbot-daemon/          # qqbot_core.exe 守护核与本地认证控制面
│   └── qqbot-studio/          # qqbot_studio.exe 纯原生 eframe/egui 桌面控制台
├── src/
│   ├── rust_cli/              # QQBotCLI.exe 低延迟原生 CLI & MCP
│   ├── build_support/         # PyInstaller spec、入口与运行包/便携包文档
│   ├── console_tools/         # 控制台 CLI / MCP / 文档与契约
│   ├── maintenance/           # build_runtime.py / package_runtime.py / verify_portable_runtime.py
│   ├── plugins/               # 内置插件（含 group_ops 等）
│   ├── providers/             # agy_cli / antigravity / dsh / openai_compatible 后端适配
│   ├── skills/                # 技能规范与插件声明
│   ├── vtuber_web/            # 浏览器 Live2D 预览与官方示例资产（附许可）
│   └── *.py                   # 核心运行时与完整回归测试
├── config.yaml.example        # 空白配置模板（含 agy_cli / gemini_web_worker / bilibili 等）
├── pyproject.toml             # Python 项目元数据与可选依赖组
├── Dockerfile / docker-compose.yml
├── .github/workflows/ci.yml   # Windows + Ubuntu CI（Python + Rust）
└── run*.bat / voice.bat       # 启动与工具脚本
```

---

## 六、测试、构建与分发打包

```powershell
# Rust 单元测试
cargo test --workspace --locked

# Python 核心回归测试
python -B -m pytest -p no:cacheprovider -q src/test_round1_fixes_20261225.py src/test_round2_fixes_20261225.py src/test_broadcast_media_fix_20261227.py src/test_mcp_and_bilibili_ops_20261227.py src/test_rust_refactor_v6.py

# 构建 5-EXE Windows 运行包（自动构建 Rust 并隔离文件锁）
python src/maintenance/build_runtime.py `
  --output build_artifacts/runtime-v6.0.0 `
  --work build_artifacts/frozen-v6.0.0 `
  --report maintenance_reports/release_v6_0_0

# 打包为干净的便携 ZIP + SHA-256
python src/maintenance/package_runtime.py `
  --runtime build_artifacts/runtime-v6.0.0/QQBot `
  --output dist/QQBot-v6.0.0-win-x64.zip `
  --name QQBot-v6.0.0-win-x64 `
  --report maintenance_reports/release_v6_0_0

# 在完全隔离的临时环境验证便携包
python src/maintenance/verify_portable_runtime.py `
  --archive dist/QQBot-v6.0.0-win-x64.zip `
  --report maintenance_reports/release_v6_0_0/portable-verify
```

---

## 七、文档索引

- **发行说明**：[QQBot v6.0.0 发行说明](QQBOT_V6_0_RELEASE_NOTES.md) · [v2.2 说明](QQBOT_V2_2_RELEASE_NOTES.md) · [v2.1 说明](QQBOT_V2_1_RELEASE_NOTES.md)
- **后端与工作流**：[Gemini Web Worker 集成指南](GEMINI_WEB_WORKER_README.md) · [控制台工具与 API](src/console_tools/README.md)
- **运行包与分发**：[五模块运行包说明](src/build_support/README.md) · [Windows 便携包说明](src/build_support/PORTABLE_README.md)
- **语音、唱歌与直播**：[语音与 DSH 说明](VOICE_README.md) · [声音训练说明](VOICE_TRAINING_README.md) · [唱歌管线说明](SINGING_README.md) · [直播与 B 站运营](BROADCAST_README.md) · [VTuber 说明](VTUBER_README.md)
