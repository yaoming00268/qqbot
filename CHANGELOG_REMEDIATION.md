# 代码整改与升级记录（v5.0.0 统一版本）

本版本统一了 Core / Studio UI / Rust CLI 版本号为 **v5.0.0**（`src/version.py`），并在完全兼容既有依赖库、SQLite 数据与配置参数的前提下完成了全部核心升级：

## 一、v5.0.0 核心升级

1. **修复【完】之后语音气泡的伴随文字与 `@` 提醒丢失问题**
   - `src/webchat_integration.py`：
     - 移除 `deliver()` 中发送语音成功后直接 `continue` 跳过文字气泡的缺陷——现在带正文的语音气泡会**同时发送伴随文字气泡与语音气泡**；
     - 新增 `_build_mention_segments()` 与 `_resolve_group_member_map()`，自动将正文中的 `@群友_后四位`、`@QQ号`、`@群昵称` 转换为真实 OneBot `{"type": "at", "data": {"qq": "..."}}` 消息段，确保群聊 `@` 正常生效。
2. **新增网页端专用公平排队器 `src/web_gemini_agent/queue.py` (`WebChatQueue`)**
   - 针对网页端单浏览器窗口易被单个会话独占的问题，实现 **Per-Scope FIFO + 跨会话 Round-Robin 公平轮转**、**`@`/主人高优先级通道**、**同会话短窗消息合并（保留每位发言者与 `@`）** 以及 **超时租约自动释放（`release_expired_leases`）**，防止单一绑定卡死导致其他会话无法传至网页端。
3. **新增无向有权图记忆结构与通讯录人物关系图 `src/memory_graph.py` (`MemoryGraph`)**
   - 基于 SQLite WAL 的零外部依赖无向有权图（规范边 `u <= v` 对称去重与权重强化），支持时间衰减多跳联想遍历（`traverse`）、对称通讯录人物关系子图（`record_person_relation` / `person_relationship_summary`）、严格条数与字符边界的标签查询（`query_by_tags(max_items, max_chars)`），并通过 `ingest_digest()` 无缝兼容现有记忆归档 JSON。
4. **升级群聊话术表 `src/slang_glossary.py`**
   - 新增 `search_by_tags(tags, query, limit)` 与 `format_bounded_context(query, tags, max_items, max_chars)`，支持按标签检索并生成严格有界的提示词上下文。
5. **完善翔实 Skill 规范（语音、标签、非人机对话与自主成长）**
   - `src/web_gemini_agent/skill_builder.py`：完整写入语音伴随文字与 `@` 规则、`[speed:数字]`/`[speed:]` 自动过渡、`[emotion:标签]`/`[emotion:]`、`[ja]/[zh]/[en]` 跨语种标签，以及去人机套话、自然多气泡节奏与有据自主成长规范。
6. **统一版本与全量测试套件**
   - 新增 `src/version.py`（`APP_VERSION = "5.0.0"`, `STUDIO_VERSION = "5.0"`），同步更新 `src/rust_cli/Cargo.toml` 与 `src/ui/web/index.html`；
   - 新增 `src/test_v5_upgrade.py`（与 `test_v4_remediation.py`、`test_gui_modernization.py` 协同覆盖全部核心路径）。

## 二、已包含的 v1–v4 全部整改成果

- `[speed:数字]` 连续语速与自动过渡段 + Python/Rust 余弦缓动交叉淡化（`src/rust_cli/src/pcm.rs`）；
- 模块化插件化现代 Studio GUI（`core/store.js`、`core/plugin_registry.js`、`plugins/modern_workbench.js`、`Ctrl+K` 命令面板、可见性降频轮询）及彻底清理 14 个旧 PySide6 文件与 4 个重复壳脚本；
- 语音标点孤立切片修复、记忆归档防 Canvas/代码块加固、WebView2 离屏保活防后台休眠、网页端 Subagent 打通与基础并发/事务缺陷修复。

## 三、v5.0.0 架构解耦与深度治理补充（2026-11-23）

- **版本单一源与安全边界加固**：`src/main.py` 与 `src/ui/studio_api.py`（修复原硬编码 `"4.0"`）统一接入 `src/version.py`；`StudioRecordsMixin._read_table()` 增加基于 `PRAGMA table_info` 的排序列名白名单校验；`src/vm_guest/agent.py` 增加启动空凭据快速失败检查；清理 `README.md` 过期 `<QQBOT_ROOT>/` 绝对路径与旧 PySide6 目录。
- **贯通 `MemoryGraph` 至主记忆通路**：`src/structured_memory.py` 在 `_project_archive()` 中自动投影至同库 SQLite WAL `MemoryGraph`（零新增数据路径、兼容旧库），并暴露 `query_memory_graph()` 与 `memory_graph_relationships()`。
- **四大巨型文件无破坏模块化分解**：
  - `src/structured_memory.py`（1,429L → ~715L）拆出 `src/memory_normalizer.py`（44 个符号全量重导出）；
  - `src/web_gemini_agent/manual.py`（1,965L → 944L）将 1,125 行 `_command()` 拆分为 `cmd_session.py`、`cmd_prepare.py`、`cmd_reply.py`；
  - `src/ui/studio_api.py`（2,055L → 745L）拆分为 `studio_api_common.py`、`studio_api_webchat.py`、`studio_api_media_voice.py`、`studio_api_records.py`；
  - `src/ui/studio_browser.py`（2,987L → 902L）拆分为 `studio_browser_helpers.py`、`studio_browser_actions.py`、`studio_browser_window.py`。
- **静默异常清零与测试套件同步**：将 `src/ui/` 下全部 58 处 `except Exception: pass` 升级为结构化 `logger.debug` 日志；同步更新 `test_v4_remediation.py`、`test_web_gemini_workflow.py`、`test_webview_studio.py`，并新增 `src/test_v5_architecture_refactor.py`。
