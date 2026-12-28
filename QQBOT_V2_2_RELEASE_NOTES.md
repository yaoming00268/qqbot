# QQBot v2.2（`5.2.0-v2.2`）发行说明

- **版本代号**：`qqbot v2.2`（`APP_VERSION = "5.2.0-v2.2"` · `STUDIO_VERSION = "5.2"` · `PROTOCOL_VERSION = "v2.7"`）
- **参考与融合来源**：结合 GitHub 开源反重力 QQBot（`hlulu123/qq-bot-hakimi`、`zz327455573/Antigravity-QQ-Bridge-Win`、`arrow1031-dev/dsh-qq-bot`）与群运营自动化实践（`joyehuang/qq-bot` / AstrBot 日报看板），对本地记忆系统 V2、群运营闭环、弹性投递与 Studio/Gemini 网页端进行全面升级。

---

## 一、核心改动

### 1. Memory Engine V3（`src/memory_guard.py` + `src/memory_v2.py`）
- **确定性写入防火墙（`memory_guard.py`）**：
  - 敏感凭证与隐私拦截：自动拦截 API Key（`sk-`、`AIza`、`ghp_`）、Bearer/JWT、私钥块、密码赋值、大陆手机号/身份证号。
  - 污染过滤与防回音护栏：屏蔽系统提示模板、控制标记（`<thought>`、`[NO_REPLY]`、`[保持安静]`）、上游 429/5xx 报错文本及机器人近期回复回音（`AntiFeedbackTracker`）。
  - 信任溯源等级：`master(100) > studio_edit(90) > user_explicit(80) > archive_extract(60) > webchat_auto(55) > ambient(40)`，低信任来源不可覆盖高信任记忆。
- **遗忘墓碑防复活**：`forget_with_tombstone()` 将条目置为 `forgotten` 并记录指纹墓碑，阻止后续自动提取重复写入，支持在 Studio 审核恢复。
- **结构化 Wiki 知识卡片与 5 通道召回**：
  - 支持 `stage_wiki_page` -> `promote_wiki_page` -> `rollback_wiki_page` -> `export_wiki_markdown`，并将已发布 Wiki 接入 `recall_unified()` 第 5 检索通道。
  - 新增 `SessionRecallDeduper` 会话级召回防复读去重与 `sleep_consolidate()` 四阶段睡眠巩固（净化 → 去重 → 归档 → 合成待审 Wiki + WAL Checkpoint）。

### 2. 统一出站守卫与弹性投递队列（`src/delivery_guard.py`）
- **`sanitize_outbound_reply()`**：出站前清理零宽/隐形字符、泄漏 `<thought>`/`<内心>`、静默标记，并拦截裸上游配额/HTTP 异常信息。
- **`markdown_to_plain_text()` + `DeliveryDLQStore`**：在 `webchat_integration.py`、`onebot_client.py`、`bot_client.py` 接入统一出站守卫与 `40034011` 纯文本降级；发送失败自动入 `delivery_dlq`，用户下次发言时通过 `pop_pending_unread()` 秒级补报。

### 3. 群运营自动化引擎（`src/group_ops.py` + `src/plugins/group_ops_plugin.py`）
- **第 5 个内置插件 `group_ops`**：支持 `/打卡`（`/checkin` 连胜统计）、`/活跃榜`（`/rank`）、`/运营日报`（`/opsreport`）、`/欢迎语`（`/welcome`）。
- **入群欢迎与复读跟风**：`plugin_system.py` 新增 `on_group_join` / `dispatch_group_join` 钩子，`onebot_client.py` 新增 `group_increase` 入群通知监听并自动建构新人图谱节点。

### 4. 网页端双端打通与 Studio 控制台升级
- **修复双库分裂**：`webchat_integration.py` 统一改用 `main_chat/identity.sqlite3` 初始化 `MemoryGraph`，并在检测到旧 `memory_graph.sqlite3` 时执行幂等无损迁移（`_migrate_legacy_memory_graph`）；任务完成后同步沉淀至 `memory_v2`。
- **Studio 前端与 API 升级**：
  - `src/ui/web/index.html` 补全加载 `plugins/v21_hub.js` 与新增 `pages/ops_panel.js`。
  - `src/ui/studio_api_v21.py` 扩展 `memory_v2_api`（墓碑/防火墙/Wiki/睡眠巩固）并新增 `ops_api`（活跃概览、7日趋势、排行、日报、迎新配置、DLQ 管理、WebChat 协同状态），严格保持只读不建库。
  - `memory_studio.js` 新增 `知识 Wiki` 与 `防火墙与墓碑` 标签页；`webchat_panel.js` 顶部新增记忆 V3 × 弹性投递实时协同条；`settings_pages.js` / `schema_labels.js` 同步补齐 `memory_v2` 与 `group_ops` 配置项。

---

## 二、本地验证命令

```powershell
python -B -m py_compile src/version.py src/config.py src/memory_guard.py src/memory_v2.py src/delivery_guard.py src/group_ops.py src/plugin_system.py src/plugins/group_ops_plugin.py src/v21_runtime.py src/webchat_integration.py src/onebot_client.py src/bot_client.py src/ui/studio_api_v21.py src/ui/webview_app.py
python -B -m pytest -p no:cacheprovider -q src/test_qqbot_v2_1.py src/test_qqbot_v2_2.py src/test_webview_studio.py src/test_skills_and_plugins.py src/test_webchat_qq_integration.py src/test_webchat_state.py
```
