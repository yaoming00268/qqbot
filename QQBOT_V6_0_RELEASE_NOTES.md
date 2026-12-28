# QQBot v6.0.0 (`qqbot-rs 6.0`) 发行说明

- **版本**：`v6.0.0`（`APP_VERSION = "6.0.0"` · `CODENAME = "qqbot-rs 6.0"` · `STUDIO_VERSION = "6.0"` · `PROTOCOL_VERSION = "v2.7"`）
- **发行日期**：`2026-12-28`
- **分发包**：`QQBot-v6.0.0-win-x64.zip`（Windows x64 便携五可执行文件套件，不含任何个人数据或账号配置）

---

## 一、重大架构升级（Rust 4-Crate Workspace）

- 新增并统一 4 个 Rust crate（`Cargo.toml` 工作区版本 `6.0.0`）：
  - **`qqbot-core`**：共享 Rust 核心库（配置缓存、原子 YAML 编辑与 `.bak` 恢复、Doctor/Hygiene 体检、SQLite WAL 只读预览、进程守护、OneBot/HTTP 网络、`gemini-web-mcp` 桥接）。
  - **`qqbot-daemon` (`qqbot_core.exe`)**：原生守护核与本地回环认证控制面，支持 `--supervise` 与 `--self-test`。
  - **`qqbot-studio` (`qqbot_studio.exe`)**：纯原生 `eframe`/`egui` 桌面控制台，彻底移除旧版 Python/PySide6/pywebview/WebView2 GUI 栈；支持深色/浅色主题、强调色、HiDPI 缩放、实时日志筛选、配置/人设编辑、维护诊断与核心启停。
  - **`qqbot_cli` (`QQBotCLI.exe`)**：低延迟原生 CLI 与 stdio MCP 服务。
- `src/maintenance/build_runtime.py` 支持自动探测 MSVC `vcvars64.bat`，并在目标 EXE 被运行中进程锁定时自动回退到隔离 `--target-dir` 构建，保证分发包始终封装最新原生二进制。

## 二、`agy_cli` 后端与安全 MCP 自由调度

- 新增独立 **`agy_cli`** 后端（`src/agy_cli_config.py`、`src/providers/agy_cli.py`、`src/providers/agy_cli_protocol.py`）：
  - 动态模型与思考强度（effort）配置，支持 `stream-json` 持久化预热会话池。
  - 预热进程池按权限签名（含 `--settings` JSON 哈希）键控，切换主人与普通群友时自动轮换进程，杜绝权限串扰。
  - 修复预热流尾包竞态（`prev_drain`）、迟到 `conversation_id` 持久化与 `ERROR` 帧清理；支持相对 `--context-file` 回退。
- **MCP 自由调度与群聊隔离**：
  - 新增 `allow_all_mcps_for_trusted: true` 与 `group_allowed_mcps: ["qqbot", "gemini-web-mcp"]` 配置项。
  - 主人 / 私聊 / 受信任后台维护回合可自由调用已安装的 MCP（`qqbot`、`gemini-web-mcp`、`bilibili-mcp`、`gflow` 等）；群聊普通成员严格限制在白名单内，且终端（`command(*)`）与本地文件编辑持续禁用。

## 三、Gemini Web Worker 集成

- 将 `gemini-web-mcp` 共享桥接与规范移植至 Rust 核心、`qqbot_cli web-worker`、QQ `/worker` 插件及可切换主后端 `gemini_web_worker`。
- 支持 DAG 缺依赖与环检测、并发批处理、类人类输入节奏、`keep_context` 保留 vs 采集后自动删除远端对话防崩、Google Drive 长输出回收（`[GWM-<subtask_id>]`）。
- 移除 `crates/qqbot-core` 中任何硬编码本机盘符路径，改用环境变量（`CONDA_PREFIX`、`GEMINI_WEB_MCP_BIN`、`LOCALAPPDATA`、`PATH`）动态探测。

## 四、稳定性与体验修复（Round-1 & Round-2 汇总）

- **智能气泡分句**（`src/messaging.py`）：按分句边界切分，保护数字/单词/URL（在中文标点前截止），防止下一条气泡出现前导 `、` / `}` / `.`。
- **斜杠命令与多模态解析**：无空格 CQ 标签剥离、空 `raw_message` 的 JSON segment 重建、斜杠识别前剥离多模态标签、支持 `/generate-image` 紧接中文文本。
- **只读命令快速直出**：`/help`、`/status`、`/skills`、`/tasks` 直接格式化中文回复并快速投递。
- **语音与日语读音优化**：补充 `お兄様 → おにいさま`、`お兄ちゃん`、`お姉様`、`お義兄さん` 等读音覆写；语音回执立即可见 `voice`/`emotion`/`language` 并持久化 `duration`。
- **视觉验证与来源去重**：输出视觉校验正确转发参考图并支持相对路径；搜索页脚 `参考来源：` 去重并尊重 `--no-include-sources`。

## 五、B 站运营与媒体投稿修复

- **授权媒体目录修复**（`src/broadcast_service.py`）：自动将 `media.cache_dir`（`data/cache/media`）纳入 `_media_roots()` 并在 `status()` 暴露，完善 `PermissionError` 与空路径 `ValueError` 提示。
- **无后缀接收文件识别**（`src/console_files.py`）：对 QQ 接收的 `name="file"` 附件，通过同尺寸 inbox 文件匹配与文件魔数推断自动补全真实扩展名（如 `.mp4`）。
- **回执与风控分类**（`src/bilibili_adapter.py`）：
  - 支持 `dyn_id_str` / `dyn_id` / 嵌套 `data` 解析，修复动态发布成功后误报 `state=unknown` 的问题。
  - 引入 `BilibiliPreSubmitError` 追踪上传阶段；预提交阶段（`PREUPLOAD`..`PRE_SUBMIT`）遇 HTTP 403/406/412 或 `code=601`（`v_voucher`）精准归类为 `state="failed"` 且日志严格脱敏（绝不打印 Cookie 或签名 URL）。
- **扩展原生 B 站操作接口**：新增/完善动态列表与删除、我的稿件列表与删除、私信会话列表与发送、视频弹幕、分享与评论删除，并同步 Rust CLI 契约快照。
- **伴生浏览器态 MCP 建议**：对于需人工登录或验证码（`v_voucher`）的场景，可搭配独立 Rust + WebView2 `bilibili-mcp` 服务由用户手动完成验证，QQBot 与本发行包不绕过任何平台风控。

## 六、Windows x64 便携分发包说明

- 文件名：`QQBot-v6.0.0-win-x64.zip`
- 内含五个可执行文件（`QQBot.exe`、`qqbot_core.exe`、`qqbot_studio.exe`、`QQBotCLI.exe`、`QQBotMCP.exe`）、共享 `_internal/` 运行时、配置模板（`config.yaml.example` / `config.agent.yaml.example`）、`README-START.md` 与 `package-manifest.json`（共 1,373 个文件）。
- 压缩包大小：`310,686,094` 字节（约 296.3 MiB；解压后 `627,520,067` 字节）
- SHA-256：`a778728979e1d9644a340454e5ab2c966359a0db85a53fe1b481a212a662e2b2`
- 隔离验证：通过 `verify_portable_runtime.py`（6 项 frozen 检查、16 项子进程/批处理检查、Rust `qqbot_studio.exe --smoke`、`qqbot_core.exe --self-test`、纯净 stdio MCP、外部中文/空格/特殊字符 `QQBOT_HOME` 与系统最小 `PATH` 检查）。

### 校验与升级步骤
1. 下载 `QQBot-v6.0.0-win-x64.zip` 与 `QQBot-v6.0.0-win-x64.zip.sha256` 到同一目录。
2. 校验哈希：`Get-FileHash .\QQBot-v6.0.0-win-x64.zip -Algorithm SHA256`。
3. 备份现有 `config.yaml`、`personas.yaml` 与 `data/` 后，完全退出旧核心进程。
4. 将新版解压至独立目录，双击 `run_gui.bat`（或设置 `$env:QQBOT_HOME='<原数据目录>'` 后启动）。
5. 注意：运行包不包含个人配置、Cookie、数据库、模型权重或 NapCat/ffmpeg/Antigravity 等外部工具。
