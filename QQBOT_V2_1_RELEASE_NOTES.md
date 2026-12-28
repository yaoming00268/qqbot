# QQBot v2.1（代号 `qqbot v2.1`）发行说明与架构升级指南

- **版本代号**：`qqbot v2.1`（`APP_VERSION = "5.1.0-v2.1"` · `STUDIO_VERSION = "5.1"` · `PROTOCOL_VERSION = "v2.6"`）
- **构建底座**：基于 QQBot v5.0.0 后修验证版全量演进，**零破坏旧数据路径、零外部新增强依赖**（纯 Python 标准库 + SQLite WAL 事务连接复用，完整兼容既有 `identity.sqlite3`、OneBot/NapCat、WebView2 Studio 与 Rust CLI）。

---

## 一、三大核心升级

### 1. 更有人性的 Bot（从“客服反射”到“持续主体”）
完整落地四支柱拟人化架构：
- **内部状态引擎（`src/inner_state.py`）**
  - **情绪与精力惯性（`MoodState`）**：引入 45 分钟情绪半衰期、昼夜节律精力曲线与高频刷屏精力损耗；情绪效价设安全上下限（`[-0.75, 0.95]`），杜绝负向惯性演化为辱骂。每轮仅注入 `<= 35` 字自然语言状态摘要，不暴露原始浮点数值。
  - **观点与好恶账本（`stance_ledger`）**：强约束必须附带 `evidence_ref` 来源依据（禁止无中生有编造经历），支持同向印证强化与被说服后的观念转变记录，并自动同步 `kind="stance"` 节点至 `MemoryGraph`。
  - **后台平行生活念头队列（`thought_queue`）**：将 `exploration.py`、兴趣雷达与后台阅读产出沉淀为带 24–72 小时 TTL 的半成品念头；支持**群聊关键词偶发共振**与**低频冷场主动分享**（内置每群每日 `<= 2` 次硬上限与深夜静默勿扰护栏）。
- **两阶段潜台词协议与非对称表达节奏**
  - `src/web_gemini_agent/tag_parser.py`：支持 `<thought>...</thought>`、`<内心>...</内心>`、`【潜台词·...】` 提取与发送前彻底剥离（保护 Markdown 代码块，支持流式未闭合尾部检测），潜台词存入 `ParsedWebReply.inner_thought` 永不外泄至 QQ。
  - `src/reply_policy.py`：新增 `plan_reply_rhythm()` 非对称长度预算（日常闲聊压缩至 0–60 字或表情/留白，命令与主人明确提问自动豁免）、`compute_bubble_delays()`（1.2s–3.5s 拟真打字停顿）与 `detect_ai_cliche()` 反客服套话检测。
  - `src/prompt_builder.py`：在 `compose_system_prompt()` 新增可选参数，无缝注入 `<= 120` 字内部状态快照、节奏建议、两阶段潜台词规范、四维记忆与已启用插件文档。

### 2. 更完整的记忆（四维融合记忆引擎 `src/memory_v2.py`）
在复用 `identity.sqlite3` 同一数据库与事务连接的基础上，构建四维融合记忆系统：
1. **情景记忆（Episodic）**：对接 `StructuredMemory` 事件表与 FTS5 检索。
2. **语义与长期事实记忆（Semantic）**：新增 `mem_v2_entries`（支持 `fact` / `preference` / `commitment` / `milestone` / `inside_joke` / `episode`），按**艾宾浩斯访问强化公式**（访问越多半衰期越长）结合重要性打分。
3. **人物与事件关系图谱（Relational Graph）**：复用 `MemoryGraph` 无向有权多跳遍历与人物亲密度摘要。
4. **主观立场记忆（Subjective Stance）**：联动 `InnerStateStore.recall_stances`，让角色不仅记得“发生了什么”，也记得“自己怎么看”。
- **自动冲突消解与记忆巩固**：同 `(entity_key, attr_key)` 写入新事实时自动将旧记录标为 `superseded` 并保留审计链；`consolidate()` 自动合并重复记忆并归档低权重陈旧噪声。

### 3. 多拓展功能与统一插件架构（`src/plugin_system.py` + `src/plugins/`）
- **声明式统一插件系统（`src/plugin_system.py`）**
  - 支持 `PluginManifest`、全生命周期钩子（`on_load` / `on_unload` / `on_message` / `on_command` / `on_before_reply` / `on_after_reply` / `on_idle_tick`）、自动桥接 `SkillManager`、错误隔离（单插件异常不影响核心运行）、`/plugins [list|enable|disable]` 聊天内管理、启停状态原子持久化（`plugin_state.json`）以及外部 `plugins/*.py` 第三方插件自动发现。
- **4 个内置官方拓展插件（`src/plugins/`）**
  1. `reminder_plugin.py`（日程提醒与倒计时）：`/remind`、`/reminders`、`/delremind`、`/countdown`，支持自然相对/绝对时间、后台 `on_idle_tick` 到点触发，并同步里程碑至四维记忆。
  2. `group_digest_plugin.py`（群聊金句与话题小结）：被动记录群聊活跃度，支持 `/quote add|random|list` 收录与抽选金句、`/digest` 一键生成近 24h 群聊小结。
  3. `fun_toolbox_plugin.py`（群聊互动娱乐工具箱）：TRPG 掷骰 `/roll 2d6+3`、帮选 `/choose`、每日运势 `/fortune`、群内实时投票 `/poll` + `/vote`。
  4. `interest_radar_plugin.py`（兴趣雷达与见闻渗入）：`/radar add|list|remove|push`，将关注的主题见闻直接桥接写入 `InnerStateStore.thought_queue`，实现自然“顺嘴分享”。
- **Studio 桌面端与配置集成**
  - `src/config.py` & `config.yaml.example`：新增 `humanization`、`memory_v2`、`plugins` 三组强类型配置（全部带安全默认值，兼容旧版 `config.yaml`）。
  - `src/ui/studio_api.py` & `src/ui/web/plugins/v21_hub.js`：新增 **QQBot v2.1 控制台** 面板，支持实时查看情绪/精力/立场/念头队列、四维记忆分布以及一键启停后端插件。

---

## 二、新增与更新文件清单

| 路径 | 说明 |
| --- | --- |
| `src/inner_state.py` | 新增：v2.1 内部状态引擎（情绪半衰期、品味账本、平行生活念头队列） |
| `src/memory_v2.py` | 新增：v2.1 四维融合记忆引擎（艾宾浩斯衰减、冲突消解与巩固） |
| `src/plugin_system.py` | 新增：v2.1 统一插件架构（生命周期、命令分发、故障隔离、热发现） |
| `src/plugins/reminder_plugin.py` | 新增：日程提醒与倒计时官方插件 |
| `src/plugins/group_digest_plugin.py` | 新增：群聊金句与 24h 小结官方插件 |
| `src/plugins/fun_toolbox_plugin.py` | 新增：掷骰/帮选/运势/群投票娱乐工具箱插件 |
| `src/plugins/interest_radar_plugin.py` | 新增：兴趣雷达与平行生活念头桥接插件 |
| `src/ui/web/plugins/v21_hub.js` | 新增：Studio WebView2 前端 v2.1 控制台插件 |
| `src/test_qqbot_v2_1.py` | 新增：覆盖全部 v2.1 能力的隔离单元测试与集成测试集 |
| `src/version.py` | 更新：版本号升级为 `5.1.0-v2.1`（`CODENAME = "qqbot v2.1"`） |
| `src/web_gemini_agent/tag_parser.py` | 更新：支持 `<thought>`/`<内心>`/`【潜台词·...】` 剥离与流式未闭合检测 |
| `src/reply_policy.py` | 更新：新增非对称回复节奏预算、多气泡停顿计算与反套话检测 |
| `src/prompt_builder.py` | 更新：支持注入内部状态快照、节奏建议、潜台词协议、四维记忆与插件文档 |
| `src/structured_memory.py` | 更新：新增 `inner_state()`、`unified_memory()` 与 `recall_unified_memory()` 事务复用接口 |
| `src/proactive_chat.py` / `src/exploration.py` | 更新：新增平行生活念头入队与冷场自然分享桥接函数 |
| `src/config.py` / `config.yaml.example` | 更新：新增 `humanization`、`memory_v2`、`plugins` 配置段 |
| `src/ui/studio_api.py` / `src/ui/web/index.html` | 更新：暴露 v2.1 Studio API 并加载前端 v2.1 控制台 |

---

## 三、本地验证与升级步骤

1. 解压 `qqbot_v2.1.zip` 后，将您原有的宿主运行期数据（`config.yaml`、`personas.yaml`、`data/`、`napcat/`、`*.sqlite3`）迁入目录即可直接平滑升级（所有新表均为 `CREATE TABLE IF NOT EXISTS` 自动初始化，旧数据零丢失）。
2. 如需调试源码，按原契约设置环境变量 `QQBOT_USE_SOURCE=1` 运行 `run.bat` 或 `run_gui.bat`。
3. 运行 v2.1 自动化测试验证：
   ```bash
   python -B -m pytest -p no:cacheprovider -q src/test_qqbot_v2_1.py
   ```
   （或直接使用标准库运行：`python -B -m unittest -v src/test_qqbot_v2_1.py`）
