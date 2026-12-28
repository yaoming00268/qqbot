# QQBot v6.0.0 多模块运行包

2026-12-28 v6.0.0 版：同步打包 Rust 4-Crate Workspace（`qqbot_core.exe`、`qqbot_studio.exe`、`QQBotCLI.exe`）与 Python 核心（`QQBot.exe`、`QQBotMCP.exe`），新增 `agy_cli` 实时后端、`gemini-web-worker` 集成、受信任回合 MCP 自由调度、Round-1/Round-2 修复及 B 站运营与媒体投稿修复。发行说明与校验方法见 `_internal/QQBOT_V6_0_RELEASE_NOTES.md` 与 `_internal/GEMINI_WEB_WORKER_README.md`。

2026-11-16 声音训练版新增标注语料导入、自动切分转写、GPT-SoVITS 角色微调、留出集验证与注册。语音角色切换立即保存并显示 Bot 应用回执。使用步骤见 `_internal/VOICE_TRAINING_README.md`；`voice.bat train status` 可查询训练数据与任务。角色语料、训练权重和独立 GPU 环境留在数据目录，不包含在干净运行包中。

2026-11-14 版包含 GPT-SoVITS 语音工作室、日语假名词典、腾讯 SILK 编码器与官方 DeepSeek Harness SDK 运行时。语音语言和情绪切片在控制台选择，主代理按语境通过 CLI 选择文字或 QQ 语音。独立引擎/ATRI 模型安装、试听、混语和 DSH 配置见 `_internal/VOICE_README.md`（源码见根目录同名文件）。DSH 默认不切换；启用时需配置自己的模型凭据。

`QQBot.exe --home <数据目录> --module voice status` 查询本地配置；`prepare --text "一緒に本を読む。"` 检查分词；`setup --python C:\Python312\python.exe --device cuda` 准备独立推理环境。便携 ZIP 另带 `voice.bat` 入口。GPU 环境和角色权重放在数据目录外部工具区，未混入 Bot 主程序；全新包默认关闭语音。

`QQBot.exe`（Python 核心）、`qqbot_core.exe`（Rust 守护核与本地认证控制面）、`qqbot_studio.exe`（原生 Rust `eframe`/`egui` 桌面控制台）、`QQBotCLI.exe`（低延迟 Rust 命令行）、`QQBotMCP.exe`（stdio 服务）共同组成运行包；其中 Python 入口共享 `_internal` 中的 Python 运行时与 DLL，Rust 可执行文件为独立原生二进制。整体复制运行目录，不要拆开移动 EXE，也不要删除 `_internal`。适用于具有系统 ICU 的 Windows 10/11 x64，桌面控制台不再依赖 Python GUI、PySide6 或 Microsoft Edge WebView2 Runtime。不采用单文件临时解压，不在启动时编译项目源码；仍需正常导入模块，模型和网络等待时间不由封装消除。

现有项目直接双击根目录 `run_gui.bat` 或 `run.bat`，优先使用编译运行包，并通过 `--home` 复用原账号配置、人设、记忆、缓存和已安装的 NapCat/QEMU。设置环境变量 `QQBOT_USE_SOURCE=1` 可回到源码入口。不要同时启动两个操作同一账号的核心服务。

根目录启动脚本先读取 `runtime/active-runtime.txt` 中相对于 `runtime` 的运行包目录；不存在或所选 EXE 缺失时，回退到 `runtime/QQBot`（`run_gui.bat` 优先使用 `QQBOT_RUNTIME`、`target/release/qqbot_studio.exe`、`target/debug/qqbot_studio.exe` 或选定运行包中的 `qqbot_studio.exe`）。更新时可以把验证后的五模块运行包放在独立版本目录，再修改这一行路径。正在运行的旧进程继续使用原文件，退出控制台并从 `run_gui.bat` 重新打开后才使用新版。

2026-11-10 结构化记忆版保留原会话 CID 与身份；协议变动和个人成长分别增量送入。启动时自动关联旧自主浏览任务的回复确认、补建旧归档的事件/人物索引。每次归档原子维护事件簿、通讯录与成长复盘待办，支持时间、人物与标签查询。自主探索默认只读工作区和已授权资料，持续保存上次发现及下一步；自主活动仍由现有开关和间隔控制。

独立部署时，把整个运行目录复制到目标 Windows x64 电脑，为它准备一个数据目录；复制 `config.yaml.example` 为 `config.yaml`，填写账号配置，再按需复制已有的 `personas.yaml`、`data` 和外部工具。运行包不包含个人配置、Cookie、记忆和测试资料。NapCat、Antigravity、浏览器、ffmpeg、QEMU 仍按功能需要单独配置。

```powershell
.\qqbot_studio.exe --home 'D:\QQBotData'
.\qqbot_core.exe --home 'D:\QQBotData' --supervise
.\QQBot.exe --home 'D:\QQBotData'
.\QQBotCLI.exe --home 'D:\QQBotData' help
.\QQBotMCP.exe --home 'D:\QQBotData'
.\QQBot.exe --home 'D:\QQBotData' --module actor status
.\QQBot.exe --home 'D:\QQBotData' --module actor run
```

MCP 的 stdout 只输出 JSON-RPC。主代理、子代理和 CLI 示例自动使用对应 EXE，并携带同一个数据目录；`qqbot_studio.exe` 启动核心时会拉起同目录的 `qqbot_core.exe`，并由守护核监管同目录的 `QQBot.exe`。

源码更新后需重新构建，运行包不会动态加载根目录 `.py`。在具备 `requirements.txt` 依赖、PyInstaller 6 与 Rust/Cargo 工具链的环境执行 `python src/maintenance/build_runtime.py --output runtime-new`，验证后再替换旧目录。构建器拒绝覆盖已有包，账号数据不在替换范围；每次构建会自动刷新 Rust `qqbot_core.exe`、`qqbot_studio.exe` 与 `QQBotCLI.exe`。包内 `build-manifest.json` 记录每个文件的哈希，便于检查版本。

2026-11-12 新增聊天积压中断合并：同一会话默认积压 3 条原始新消息后，停止当前自然回复及未发送的后续气泡，将原问题、补充消息和已发送内容一起交给 AI 判断如何回复。发送中的单个接口请求先等待回执，已提交的后台任务继续执行；保留原聊天 CID 和记忆。可在 Studio 的“配置 (`config.yaml`)”页调整阈值，`bot.backlog_interrupt_messages: 0` 关闭。

启动检查：`QQBot.exe --home <临时数据目录> --check` 只导入核心，不连接 QQ 或模型；`--check-dependencies` 额外检查 OCR、网页端等依赖。Rust 守护核自检用 `qqbot_core.exe --home <临时数据目录> --self-test`；原生 Rust GUI 冒烟检查用 `qqbot_studio.exe --home <临时数据目录> --smoke`（输出 `engine: "rust-egui"` 诊断 JSON，不启动核心或连接模型）。真实验收需由用户正常启动。

2026-12-25 Studio 全面重构为纯原生 Rust (`crates/qqbot-studio`, `eframe`/`egui` + `qqbot-core`) 桌面应用 `qqbot_studio.exe`，彻底移除旧版 Python/PySide6/pywebview/WebView2 GUI 栈。外观偏好（浅色/深色主题、强调色、缩放比例与自动刷新周期）保存在数据目录 `data/studio/appearance.json`，直接复用已有 `config.yaml`、`personas.yaml`、`data/` SQLite WAL 数据库与日志目录。点击界面中的“停止核心”会通过 `qqbot_core.exe` 控制面平滑停止核心服务；直接关闭 Studio 窗口仅退出监控界面，已启动的后台核心服务保持运行。
