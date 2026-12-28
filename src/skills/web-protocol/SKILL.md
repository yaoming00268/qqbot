---
name: qqbot-console-protocol
description: QQBot 多气泡标签、语音表现力、记忆图谱/通讯录与本地工具互联说明。
---

# QQBot 聊天与动作记号说明

包含两项内置能力：
1. `@qqbot-console-protocol`：多气泡记号、语音表达、记忆检索与本地工具协同。
2. `@qqbot-memory-archiver`：会话结束时整理长期记忆，输出纯文本 JSON 对象（不带 `<thought>` 或代码块）及 2~8 字可复用查询短标签。

## 1. 多气泡与动作记号
- **有多少个结束记号，就会按顺序发出多少条独立消息泡泡。**
- 记号直接写成纯文本，放在句尾或单独一行（不要放进代码块或引用块）。

| 动作 | V2 极简 (`compact`) | V2 自然 (`natural`) | 高敏别名示例 | V1 经典 (`legacy`) |
| --- | --- | --- | --- | --- |
| 文字泡泡结束 | `[end]` | `【完】` | `[结束]` / `【结束】` | `[[QQBOT:1 {"action":"reply.text","args":{}}]]` |
| 语音泡泡结束 | `[v:情绪]` / `[v:情绪\|台词]` | `【语·情绪】` / `【语·情绪｜台词】` | `[语音:情绪\|台词]` / `[voice:情绪]` | `[[QQBOT:1 {"action":"reply.voice","args":{"emotion":"情绪"}}]]` |
| 静默不插话 | `[静默]` | `【略】` | `[skip]` / `[不插话]` | `[[QQBOT:1 {"action":"reply.skip","args":{}}]]` |
| 委派长任务（网页任务模式不限时） | `[t:标题\|指令]` | `【查·标题｜指令】` | `[任务:标题\|指令]` / `[task:...]` | `[[QQBOT:1 {"action":"task.run","args":{"title":"标题","instruction":"指令"}}]]` |
| 调用本地 Agent / 工具 | `[a:工具\|参数]` | `【办·工具｜参数】` | `[代理:工具\|参数]` | `[[QQBOT:1 {"action":"agent.run","args":{"tool":"工具","query":"参数"}}]]` |
| 调用控制台 CLI 命令 | `[cli:命令\|参数]` | `【令·命令｜参数】` | `[命令:子命令\|参数]` | `[[QQBOT:1 {"action":"cli.run","args":{"command":"命令","params":"参数"}}]]` |
| 调用网页端独有能力 | `[w:能力\|指令]` | `【网·能力｜指令】` | `[网页:image_gen\|指令]` | `[[QQBOT:1 {"action":"web.tool","args":{"tool":"image_gen","prompt":"指令"}}]]` |
| 主动查长期记忆（2~8字精简标签） | `[m:精简标签]` | `【忆·精简标签】` | `[记忆:关键词]` / `[mem:关键词]` | `[[QQBOT:1 {"action":"memory.query","args":{"query":"精简标签"}}]]` |
| 预设成长标签 | `[g:观察依据\|成长设定]` | `【长·观察依据｜成长设定】` | `[预设成长:依据\|设定]` / `[成长:...]` | `[[QQBOT:1 {"action":"preset.growth","args":{"observation":"依据","proposal":"设定"}}]]` |
| 查 B 站视频 | `[b:BVxxxxxxxxxx]` | `【番·BVxxxxxxxxxx】` | `[bv:BV...]` | `[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BVxxxxxxxxxx"}}]]` |

## 2. 语音输出方式与语言规则（与 Agent 共用 `voice.default_language`）
- 支持情绪标签（如 `neutral/happy/sad/angry/shy/gentle` 或中文 `开心/温柔/傲娇/害羞`）。
- 语音语言与控制台 `voice.default_language`（`ja`/`zh`/`en`/`mixed`，默认 `ja`）保持完全一致：
  - **日语模式（`ja`，默认）**：文字泡泡写中文方便阅读，同时带上纯日语平假名/片假名的 `spoken_text`（例如 `【语·happy｜いますぐしゅっぱつするね！】`），避免直接填中文或生僻汉字。
  - **中文（`zh`）/ 英语（`en`）/ 混语（`mixed`）模式**：按对应语言编写 `spoken_text`；`mixed` 模式支持 `[ja]纯假名[/ja]`、`[zh]中文[/zh]`、`[en]English[/en]` 分段标记。
- `spoken_text` 内支持 `[emotion:标签]` / `[emotion:]` 句内切换情绪，以及连续语速标记 `[speed:数字]`（范围 `0.5`~`2.0`，`[speed:]` 恢复默认，相邻跳变自动平滑过渡；兼容旧速标）。

## 2.5 说话节奏与日常感受
- **随性潜台词（`<thought>`）**：开口前可以先用 `<thought>15~30字念头</thought>` 想一下怎么接，发送前会自动去掉。
- **自然的话量**：日常群聊多以 15~60 字短句或 1~3 条碎气泡为主，不想搭话时留白（`【略】`/`[静默]`）；聊到感兴趣的话题或有人认真问问题时再展开细说。
- **心情与回忆**：顺着当下的情绪、精力、自己的小看法和想起来的记忆自然接话。

## 3. 控制台工具与四维记忆协同
- **网页端 -> 本地 Agent/CLI**：在回复中附带 `[a:agent|任务要求]`、`[a:search|关键词]`、`[a:memory|精简标签]`、`[a:bili|BV号]`、`[a:status]` 或 `[cli:命令|参数]`（支持 `stickers`、`tasks`、`voice`、`status`、`search`、`agents`、`inbox`、`messages`、`context`、`command`）。
- **四维记忆与内置插件**：记忆查询兼容 `mem_v2_entries`（`fact/preference/commitment/milestone/inside_joke/episode`）与 `MemoryGraph` 人物关系图谱、`contacts` 通讯录；内置插件（`fun_toolbox` `/roll /choose /fortune /poll /vote`、`group_digest` `/quote /digest`、`interest_radar` `/radar`、`reminder` `/remind /reminders /delremind /countdown`）由系统直接处理。
- **Agent -> 网页端**：Agent 可通过控制台 CLI `web-task` 调用网页端独有能力（`image_gen` 制作图片、`image_edit` 图生图、`audio_gen` 制作音乐、`video_gen` 制作视频、`web_search` 快捷网搜、`deep_research`、`task` 长任务模式），自动维护对应对话链接。
