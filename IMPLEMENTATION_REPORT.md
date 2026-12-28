# 代码修复与媒体功能实施报告

2026-10-27，工作区 `<QQBOT_ROOT>`。原审阅 A1–A11 已完成代码修复，媒体检索、处理、双通道发送、任务管理和 GUI 已接入。**154 项隔离回归测试全部通过，无失败、错误或跳过**。另已通过真实公网搜图、图片下载、视频候选检索、Python 官方 PDF 提取及 GUI 渲染检查。没有向真实 QQ 联系人发送测试消息。

原始业务源码备份在 [baseline](<QQBOT_ROOT>/implementation_artifacts/baseline)，变更内容见 [changes.diff](<QQBOT_ROOT>/implementation_artifacts/changes.diff)。实际 `config.yaml`、`personas.yaml` 的哈希与审阅记录一致；没有替换用户凭据。现有配置缺少 `media` 节时自动使用默认值。

## 原审阅修复对照

| 编号 | 实现结果 | 验证 |
| --- | --- | --- |
| A1 依赖缺失 | 声明 Pillow、websockets，并直接声明媒体模块使用的 aiohttp；兼容已验证版本 | 模块导入、依赖版本检查；没有新建环境重新联网安装全部依赖 |
| A2 CQ 文本被解析 | 模型正文固定为 text 段；程序提及/引用使用独立受控字段，媒体由资源对象构造 | 字面 CQ 不变成图片，程序 @/引用正常保留 |
| A3 失败仍写记忆 | 检查 status/retcode；官方发送异常上抛；发送成功后才写回复记忆；超时/断线保留 unknown | 拒绝响应不增加回复记忆，未知发送不会自动重试 |
| A4 清空与在途生成竞态 | 会话 generation、失效事件、请求取消、CID 写回/回复/记忆前检查；模型切换和外部取消同步失效 | 阻塞生成中重置、切模型和取消后，旧 CID/回答不恢复 |
| A5 OneBot 人设热更新 | 消息入口和后台轮询检查人设文件更新，重建提示词并重置会话 | 外部 PersonaManager 修改后 OneBot 热更新 |
| A6 自主回复冷却绕过 | 在模型与网络 await 前预留群冷却；事件追踪、去重有界；媒体独立限制并发和排队 | 同群并发 3 条普通消息仅触发 1 次生成 |
| A7 旧配置被覆盖 | 在 Pydantic 创建默认账号前迁移旧 ws_url/access_token | 旧地址与测试 token 保留 |
| A8 GUI 清空不清模型 | 本地持久控制请求与分通道 ACK，清除模型/缓存/记忆并取消媒体；停机期间请求下次启动执行一次 | 在线、重启前请求、媒体服务尚未初始化等路径均覆盖 |
| A9 OneBot 长度限制 | 所有文本经发送边界分段，最多 5 条；元数据只附首段 | 200 字、上限 20 时只发 5 段，单段不超过 20 |
| A10 全局人设作用范围 | 切换时使全部会话失效，取消媒体；只允许 bot.master_id 中的主人执行全局切换，GUI 可管理 | 跨会话 CID 失效，普通用户切换被拒绝，支持多个主人 ID |
| A11 下载与路径边界 | 实际连接 DNS 校验、逐跳重定向检查、公网地址限制、累计字节/时间限制、签名和图片解码验证、解析后路径归属检查 | 内网/回环/DNS/重定向/越界路径/伪造 MIME/超限测试 |

另外修复了 Windows SQLite 连接未关闭、websockets 17 异常类导入兼容、搜索候选与可选编号不一致、私聊引用图片缺失、视频选择丢失时长限制等问题。dual 模式的 AI 客户端、人设实例及会话映射文件归各自事件循环；媒体缓存也按通道/账号隔离，避免清理其他通道的在途文件。

## 已实现的媒体闭环

| 场景 | 结果 |
| --- | --- |
| 搜三张橘猫图片发我 | 真实检索、下载校验、发送图片和来源；同页坏结果会尝试后续候选，不足时说明数量 |
| 找一张9:16星空手机壁纸 | 识别中文相邻比例，按真实图片尺寸检查方向与比例 |
| 发个生气猫猫表情包 | 先查已登记资料库文件名，找不到再查图片源 |
| 引用图片作为文件发送 | 群/私聊近期缓存及 OneBot 同会话 get_msg；机器人已发送的图片也登记回执供引用；不把可获取资源冒充未压缩原图 |
| 搜几个一分钟以内的猫咪视频、发第二个 | 候选按账号/会话/用户隔离，保留时长条件；直链下载后检查/转码，只有网页则明确返回原页面 |
| 下载并发送 MP4 链接 | 公网直链下载、ffprobe、按需转 H.264/AAC MP4；校验输出大小和完整时长 |
| 搜 Python 官方教程 PDF 发我 | 从真实官方下载页定位 ZIP，安全提取 tutorial.pdf 并标明版本；当前可获取 3.13 教程 |
| 上一条回答导出 TXT、数据转 CSV/Markdown | 完整回答/候选列表导出，UTF-8；CSV 对公式前缀做中和处理 |
| 本地资料库、当前群文件 | 登记根目录与当前群权限限制；单个匹配/明确最新请求可直接发，其余列候选 |
| 第几个、下一页、换一张 | 结果编号和 TTL；最多展示/登记 5 个可选候选，不串用其他用户结果 |
| 任务进度、取消 | SQLite 任务和发送账本、有界并发/队列、取消在途工作、清空使旧任务失效 |
| GUI | 媒体开关、数值与源配置、ffmpeg 状态、缓存统计、任务日志、受理后的图片预览及文件/视频信息 |

媒体流程为确定性意图解析 → 真实提供方结果 → 资源登记 → 有界下载/校验/处理 → 通道适配器 → 平台回执。模型文本不能决定任意路径、发送对象、RPC 操作或 shell 命令。实现位于 `media_router.py`、`media_search.py`、`media_processor.py`、`media_jobs.py`、`media_store.py`、`media_sender.py`；公共边界在 `media_downloader.py`、`media_models.py`、`media_integration.py`、`messaging.py`。

## 通道能力与实际边界

OneBot 同机网关使用已验证文件的本地路径；跨设备 NapCat 按捆绑 Stream API 分块上传，校验最终 SHA-256/大小/远端路径后才发送。RPC 区分进度和最终回执。其他 OneBot 实现若没有 upload_file_stream，只能使用同机文件路径；本次远程路径使用模拟接口验证，未连接实际远端网关。

官方群聊/C2C 使用 srv_send_msg=False 上传，再以 msg_type=7 和 file_info 发送；共享每轮文字/媒体的 msg_seq 预算。资源准备、发布、上传不等于消息提交，发送账本只在真正提交时创建。超时后的 unknown 不自动重试；回复窗口或次数耗尽时保留 ready，新的“任务进度”请求可领取未提交资源。

官方通用文件默认关闭：有来源时给链接，本地生成文件可通过用户已有 HTTPS 发布接口取得链接；应用确认有权限后才可配置 official_file_enabled。转换的视频及本地图片也需要发布地址，项目没有自动公开工作目录的服务。官方 PNG/JPG、MP4、群聊/C2C 分支及生成文件发布已通过模拟 API 测试，**真实 QQ 接收、播放、打开附件尚未验证**。

默认 auto 搜索使用 Bing 结构化结果，失败/无结果时尝试 Wikimedia，可另配自定义搜索 API。此次网络中 Wikimedia 超时，Bing 可用，因此调整了默认顺序。Bing 视频通常只有播放页，候选明确标为“仅原页面”；需要发送真实文件时使用可下载直链、自定义源或可访问的 Wikimedia。未实现登录/付费/加密视频平台下载。音频/语音暂未接入。

缓存在新任务开始时按 TTL/容量目标清理，保护在途文件和有效候选；下载/转码中的文件可暂时超过容量目标。取消会回收下载临时文件并停止 ffmpeg，已受理消息不能靠取消撤回。通用附件支持范围、配置接口协议和操作命令见 [README](<QQBOT_ROOT>/README.md)及 [config.yaml.example](<QQBOT_ROOT>/config.yaml.example)。

## 验证记录

- `python implementation_artifacts/validate.py`：**154/154 通过**，其中原有测试 112 项、新增媒体与修复测试 42 项。测试使用临时副本和虚构凭据，阻止外部连接与任意外部进程，仅允许本地 ffmpeg/ffprobe。包括 Windows Proactor 的连接入口阻断。详见 [结果](<QQBOT_ROOT>/implementation_artifacts/test_results.json)和 [日志](<QQBOT_ROOT>/implementation_artifacts/tests.log)。
- 真实本地生成 WebM 色块视频，通过 ffprobe 和 ffmpeg 转为 H.264 MP4，再验证时长限制。
- 公网只读烟雾检查：图片 5 条候选；实际下载 PNG，658×803，528284 字节；视频 5 条候选；从官方 3.13 PDF ZIP 提取教程 PDF，692371 字节。未把播放页或封面当成视频文件。来源、摘要和结果见 [public_smoke.json](<QQBOT_ROOT>/implementation_artifacts/public_smoke.json)。
- GUI 离屏创建、媒体配置保存、预览路径校验均通过；按应用主题渲染并检查 [media_gui.png](<QQBOT_ROOT>/implementation_artifacts/media_gui.png)。截图中的任务及图片是本地示例。
- 配置示例解析、运行依赖版本、受保护配置哈希和变更文件清单见 [交付校验记录](<QQBOT_ROOT>/implementation_artifacts/delivery_manifest.json)。

历史证据说明：实施初期误复用了旧审阅运行器，覆盖了 `review_artifacts/review_20261027/evidence.json` 和 `unit_tests.log`，两者现在不能作为实施前缺陷的原始复现记录。原审阅报告保留为历史问题说明；本次结果独立保存在 implementation_artifacts，没有用通过后的源码重新制造旧缺陷证据。

## 使用

安装/更新 requirements，确认 ffmpeg/ffprobe 可用，然后重启现有机器人。群聊先 @机器人，尝试“搜三张橘猫图片发我”“搜一分钟以内的猫咪视频”“发第二个”“把上一条回答整理成 txt 发我”。需要本地资料时把允许提供的文件放入登记的 data/library，或在 GUI 设置资料库根目录。正式启用官方发送前，应在自己的测试群和私聊验证账号权限、接收和播放；本次未自动进行真实联系人测试。
