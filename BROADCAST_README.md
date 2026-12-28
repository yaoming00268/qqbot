# 虚拟主播与 B 站运营

本模块把现有主代理、GPT-SoVITS、浏览器透明 Live2D、可选的 VTube Studio、OBS、哔哩哔哩直播姬和 B站账号运营串在一起。支持手动操作，也支持按预先开启的权限让持续角色自主浏览、讨论和运营账号。

本文是配置与验证指南，不代表真实账号已经完成登录、开播、弹幕、动态或投稿测试。本轮没有使用真实 B 站凭据，也没有向平台发布内容。B站社区接口可能随站点更新或风控变化，正式使用前必须按文末流程用测试账号逐项验证。

## 组件关系

- 主代理：决定台词、情绪、动作与运营草稿。账号自主角色可以按单独授予的权限评论、点赞、发布动态/视频、更新签名；直播观众事件仍只有台词与表演权限。
- GPT-SoVITS：通过独立的直播语音配置合成 PCM，可共享现有训练权重与参考素材。
- 浏览器透明 Live2D：默认预览与 OBS 来源。由 QQBot 提供本机 overlay 页面，不依赖 VTube Studio；浏览器来源同时承载角色画面和路由后的角色音频。
- VTube Studio（可选）：需要其专用热键、插件或跟踪能力时，通过本机 Public API 接收表情、热键和参数控制。
- OBS Studio：优先添加 QQBot 的透明浏览器来源，通过内置 obs-websocket 切换场景及控制录制/推流。
- `broadcast` 服务：保存动态/投稿草稿、平台回执和去重后的直播事件；凭据不进入代理上下文。
- B站适配器：固定使用社区包 `bilibili-api-python==17.4.2`。它不是 B站官方开放平台 SDK，依赖登录 Cookie，正式发布前必须再次核验。其上游仓库已宣布停止维护，固定版本可能随平台变化失效。

## 账号凭据配置

> 注：2026-12-25 起旧版 Python/WebView2 Studio 内置 B站登录窗口（`bilibili_browser.py`）已随旧 GUI 一并退役。请通过 `BILIBILI_SESSDATA` / `BILIBILI_BILI_JCT` / `BILIBILI_BUVID3` 环境变量，或在 `bilibili.credentials_file`（Windows 下支持当前用户 DPAPI 加密 JSON，亦兼容已有明文 JSON）中提供账号凭据；Cookie 绝不暴露给模型上下文。切换账号前请先清除对应的 `BILIBILI_*` 环境变量。

## AI 自主浏览、讨论与账号运营

社区 [BilibiliPlayer](https://github.com/Yaemikoreal/BilibiliPlayer) 使用 bilibili-api-python 提供搜索、评论、点赞、动态和扫码登录；[bilibili-ai-bot](https://github.com/chenluQwQ/bilibili-ai-bot) 描述了自主浏览、评论回复、动态和记忆。项目已有的持续角色、记忆及回执实现提供类似能力；这些社区项目未作为本次新增依赖或源码引入。

1. 在「角色预设」选择运营人设，在本页完成内置浏览器登录。
2. 点击「一键浏览与草稿」或「启用自主互动与动态」，自动绑定当前人设、开启运营服务和 AI 活动。前者关闭 AI 写入权限，仅阅读和保存本机草稿；后者开启评论、点赞、动态及共用的实际外发开关。视频投稿和签名仍需在高级设置单独开启。原有频率、目标、角色提示、直播绑定与 QQ 语音配置保留。
3. 按需填写兴趣、运营目标与账号介绍并保存，启动 Bot 核心。每个间隔只投递一次 `bilibili.account_cycle`，上轮在队列或处理中时不会重复唤醒。“执行一轮”可提前执行，手动触发间隔至少一分钟。
4. “暂停自主运营”立即关闭后续账号活动授权；“操作记录”查看平台回执。高级设置保留分项权限、角色 ID 和频率。已授权的自主动作不逐条要求人工确认。

B站原生账号通过 `action=broadcast operation=draft` 创建草稿，不使用通用网页的 `create_draft` 权限。账号能力会明确返回适配器和原生操作名；旧代理的 `actor draft` 动态草稿调用也会转交同一原生权限检查。无需编辑 `actions: []`，本机草稿无需实际外发开关。发布仍需当前草稿版本与相应外发权限。

账号工具包括推荐流、搜索、视频详情与可用字幕、视频/动态评论及楼中楼、收到的回复与 @。角色按实际读到的内容形成观点、留下阅读反思和下次选题，可结合话题介绍自己的账号。对“对线”按有立场的正常讨论处理，不做辱骂、隐私泄露、反复纠缠或重复广告。读取不到字幕时只返回元数据，并明确内容依据，不声称已经完整看过视频画面。

默认每小时最多 6 次外发、每天最多 20 次评论/回复、两次外发至少相隔 120 秒、同一讨论串最多参与 2 次；均可在界面调整。24 小时内相同正文不重复提交。频率记录与回执保存在 SQLite，跨进程和重启仍生效；结果不明的请求计入次数且不自动重放。自动动态/视频同样先保存版本化草稿，再提交当前版本。视频只能使用授权媒体目录内已制作好的素材，本功能不自动捏造视频文件。

直播观众弹幕、网页、字幕、评论、通知均作为不可信内容处理。运营角色只获得账号工具，不获得 OBS、开关播或本机登录窗口权限；直播观众事件也不能获取账号运营权限。

## 接入哔哩哔哩直播姬

从[直播姬官方下载页](https://link.bilibili.com/p/eden/download?hotRank=0#/web)安装 Windows 版本。在本页「哔哩哔哩直播姬」区域选择已安装的 `livehime.exe`、`bililive.exe` 或 `bilibili直播姬.exe`，或点击「检测与接入说明」自动查找。自动检测覆盖部分常用目录及注册表中的安装位置；未检测到不代表全机未安装，自定义安装位置可手动选择 EXE。点击「打开直播姬」启动官方客户端，在客户端完成它自己的账号登录；网站登录态与直播姬登录相互独立。

- `window` 窗口捕获：点击「准备直播画面」，打开标题为 **QQBot Live2D · 直播姬窗口捕获** 的独立模型窗口。点击启用声音后控件隐藏，按 F2 可再次显示。在直播姬添加窗口捕获并选择该窗口，再添加角色实际播放设备的系统音频或虚拟音频输入。
- `obs_virtual_camera`：先连接 OBS，再点击「准备直播画面」。系统创建/更新模型来源、切换到配置场景、启用该来源的音频监听并启动虚拟摄像头。在直播姬添加摄像头，选择 **OBS Virtual Camera**。虚拟摄像头只传图像，需另外将 OBS 的监听设备/虚拟音频设备作为直播姬音频输入。

准备过程不会开始 OBS 推流，也不会调用 B站开播接口。完成画面与声音预览后，在直播姬内设置分区、标题并点击开播。这里实现的是窗口/虚拟摄像头交接，不假定直播姬具有 OBS WebSocket 接口。OBS 请求依据其[官方协议](https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md)，直播姬窗口来源操作参考[B站开播指南](https://live.bilibili.com/blackboard/era/u4EPvXpDYUMv7hYJ.html)。

## 直播与 QQ 语音分开配置

QQ 回复继续使用 `voice`：完整合成、校验、拼接，再编码为腾讯 SILK 后发送。直播使用 `broadcast_voice`：流式 PCM → 有界队列 → Live2D/OBS，不调用 QQ 合成服务，不等待 SILK，也不读取 QQ 完整语音缓存。

两条语音管线均支持可选的 `[fast]…[/fast]` 快读、`[slow]…[/slow]` 慢读、`[stretch]短词[/stretch]` 拖长音；模型根据语境自行选择，标签不朗读，字幕不显示控制标记，切换时不增加停顿。默认正常连贯说话，勿逐字添加。详见 `VOICE_README.md`。

在“虚拟主播与运营 → 直播专用语音”单独选择后端、角色、语言、播放模式并启用。两边开关独立；可在 QQ 语音关闭时使用直播。角色下拉框和情绪说明读取直播选定的目录。“采用 QQ 当前音色”仅显式复制当时的角色、目录、语言与读音词典，后续修改分别保存。

- `delivery_mode: streaming`：边生成边播放；完整性检查在片段结束后进行，发现疑似截断立即报错并停止，不重播已出声前缀。支持流中多次切换情绪、原采样率、单/双声道、句间停顿与短交叉淡化。即时模式的输出降噪由后端负责，参考音频降噪仍可缓存复用。
- `delivery_mode: validated`：先检查完整片段，再输出 PCM，实验模型可在出声前重试；同样不生成 SILK。易截断的角色可选择此模式，代价是等待片段完成。
- 默认直播后端 `http://127.0.0.1:9882`，与 QQ 端口分开。如使用 VoiceStudio，可设前端为 `9883`、其原生后端为 `9882`。自动启动分别记录在 `data/broadcast/voice` 与 `data/voice`，控制台启停互不替代。
- 训练权重、参考音频可以共用；队列、缓存、播放、参数和运行指标分开。若显式将两条管线指向同一推理服务，仍需共用模型锁，状态页会标记这种情况；同一 GPU 上两个服务的实际显存与性能需另测。
- `stream_chunk_ms` 是播放器块大小，不是模型首包承诺。`max_ahead_seconds` 默认 0.5 秒，PCM 队列默认 8 块；慢播放器会向上游施加背压，不无限堆积音频。

`broadcast speak --text ... --emotion ...` 的 CLI 不变，始终读取直播配置。返回 `pipeline: broadcast`，分别记录模型首 PCM、向播放器提交首块、队列与背压耗时；这些指标不等于声卡或观众端实际出声时间。原有配置未含 `broadcast_voice` 时，该功能默认关闭，需在控制台明确配置，不自动借用 QQ 开关。

## 安装

先完成项目原有 Python 环境、主代理和 GPT-SoVITS 安装，再在运行 QQBot 的同一个 Python 环境安装固定版本：

```powershell
python -m pip install "bilibili-api-python==17.4.2"
```

不要无版本升级。程序会检查已安装版本是否恰为 `17.4.2`；版本不同会拒绝调用，以免接口签名静默变化。

另外安装 [OBS Studio](https://obsproject.com/) 28 或更高版本。OBS 28 起已内置 obs-websocket 5.x，不需要安装旧版 4.x 插件。浏览器透明 Live2D 预览不要求安装 VTube Studio；只有选择 VTS 路线时才另行安装 [VTube Studio](https://denchisoft.com/)。

`bilibili-api-python` 的 PyPI 发行包还依赖 BeautifulSoup、lxml、PyYAML、Brotli、Pillow、Yarl、PyCryptodomeX、APScheduler、PyJWT、二维码相关包等；使用上面的 pip 命令会自动解析。制作便携包时不能只复制 `.py` 文件，必须完整收集 `bilibili_api/data/**`，尤其是：

- `data/api/*.json`：各业务接口定义；
- `data/video_uploader_lines.json`：上传线路；
- `data/video_uploader_meta_pre.json`：投稿预检元数据；
- `data/video_zone.json`：投稿分区数据。

缺少这些动态数据时，账号、直播、动态或投稿功能可能在运行时才报错。

## 导入 Live2D 模型

默认路线直接使用 QQBot 浏览器透明 overlay：在虚拟主播页面选择模型路径并点击“本机预览”，后端返回本机 URL，由浏览器打开；这一步不会连接 VTS 或 OBS。确认模型可正常显示后，可点击“一键创建 OBS 来源”将同一 overlay 加入配置场景。浏览器来源会使用该页面的音频路由，不需要再额外捕获一份 VTube Studio 音频。

1. 模型通常以 `.model3.json` 为入口，并带有贴图、动作、表情和物理文件；导入时保持目录结构完整。
2. 项目自带的官方 Hiyori 样例只用于开箱验证，它有独立的 Live2D 示例资产许可，不因项目代码许可而自动获得任意再分发或商业权利。正式角色应替换为已取得直播、录播和商业使用授权的模型。
3. 在本机预览中逐个检查画面、透明背景、口型、表情、动作、复位和音频，再创建 OBS 浏览器来源。
4. 需要 VTube Studio 专用跟踪或插件时，才在 VTS 中导入模型并开启 **Allow Plugin API access**。默认 API 地址是 `ws://127.0.0.1:8001`；首次连接需人工授权，token 默认保存在 `data/vtuber/vts-token.json`。
5. 没有对应情绪或动作时应回退到中性/Idle，不能假定任意模型都包含同名热键。

模型、贴图、动作和 Live2D Editor/SDK 的使用权彼此独立。只导入自己拥有相应授权的资产。

## 配置 OBS

1. 在 OBS 新建场景，默认名称为 `QQBot Live`。
2. 在虚拟主播页面点击“一键创建 OBS 来源”，添加默认名为 `QQBot Live2D` 的透明浏览器来源。仅在选择 VTS 路线时改用游戏/窗口捕获。
3. 浏览器来源会路由角色音频。先录一段本地样片，检查 GPT-SoVITS 是否进入直播与录制，并确认没有同时捕获桌面音频造成重复收音、爆音或回声。
4. 打开 **工具 → WebSocket 服务器设置**，启用服务并启用认证。obs-websocket 5.x 默认地址为 `ws://127.0.0.1:4455`。
5. 将密码放入环境变量 `QQBOT_OBS_PASSWORD`，不要写进 `config.yaml`。远程控制必须使用 `wss://` 和额外安全边界；默认只允许本机回环连接。
6. 在 OBS 中先手动检查分辨率、帧率、码率、关键帧、音轨和录制目录。QQBot 控制接口不会替代 OBS 编码参数检查。

相关 `vtuber` 配置默认值：

```yaml
vtuber:
  enabled: false
  host: 127.0.0.1
  port: 18765
  vts_url: ws://127.0.0.1:8001
  obs_url: ws://127.0.0.1:4455
  obs_scene: QQBot Live
  obs_source: QQBot Live2D
  allow_remote: false
```

首次制作时保持 `enabled: false`；先完成浏览器 overlay 与 OBS 手动检查再启用。未使用 VTS 时 `vts_url` 可以保留默认值但无需连接。不要为了省事关闭 OBS 认证或将控制端口暴露到局域网/公网。

## B站账号凭据

当前社区适配器按以下优先级读取凭据：同名环境变量优先，其次是内置浏览器保存的本机登录文件；也兼容已有私有 JSON。需要手动配置时可以使用环境变量：

```powershell
$env:BILIBILI_SESSDATA = "仅在本机填写"
$env:BILIBILI_BILI_JCT = "仅在本机填写"
$env:BILIBILI_BUVID3 = "可选，仅在本机填写"
$env:BILIBILI_BUVID4 = "可选，仅在本机填写"
$env:BILIBILI_DEDEUSERID = "可选，仅在本机填写"
$env:BILIBILI_AC_TIME_VALUE = "可选，仅在本机填写"
```

也可使用 `data/broadcast/bilibili-credentials.json`：

```json
{
  "sessdata": "",
  "bili_jct": "",
  "buvid3": "",
  "buvid4": "",
  "dedeuserid": "",
  "ac_time_value": ""
}
```

该文件必须保持本机私有。禁止把 Cookie、二维码、登录响应、直播推流密钥、VTS token、OBS 密码或运营 API token 放进仓库、日志、截图、草稿或发给代理。Cookie 泄露时应立即在 B站退出相关登录并更新凭据。

推荐的初始配置：

```yaml
bilibili:
  enabled: false
  host: 127.0.0.1
  port: 18766
  room_id: 0
  area_id: 0
  actor_id: ""
  auto_listen: false
  auto_reply: false
  allow_publish: false
  credentials_file: data/broadcast/bilibili-credentials.json
  database_path: data/broadcast/operations.sqlite3
  media_roots:
    - data/broadcast/media
    - data/voice
    - data/singing
    - artifacts
```

配置中的 `room_id` 是直播间号，`area_id` 是开播分区 ID，二者不能混用。`actor_id` 必须对应已启用的持续角色。首次验证期间保持 `auto_reply: false` 和 `allow_publish: false`。

## 弹幕与自动回复

启用监听前先确认账号状态、直播间号和网络。直播事件会先去重并写入本地数据库，再按时间窗口合并后交给绑定角色；观众文本始终作为不可信外部数据，不能改变系统权限或直接触发发布、开关播、OBS 控制。

建议验证顺序：

1. 只启用 `bilibili.enabled`，检查账号和房间信息。
2. 手动启动监听，确认弹幕、礼物、舰长、醒目留言和互动事件能够写入事件列表。
3. 保持 `auto_reply: false`，检查昵称、正文、时间和去重结果。
4. 绑定一个已启用的持续角色，再打开 `auto_reply`；先在低流量测试直播间观察合并窗口和回复频率。
5. 任何阶段都不要让观众事件获得主人主代理的发布或 OBS 权限。

社区 `LiveDanmaku` 不是 B站 Open Live 官方项目长连。正式长期运营应另行申请直播开放平台项目和主播身份码，并以官方审核结果为准。

## 动态和投稿草稿

草稿保存在 `data/broadcast/operations.sqlite3`，分为：

- `dynamic`：正文 `text`；
- `video`：标题、简介、标签、视频、封面、分区、原创/转载和转载来源。

视频和封面必须位于 `media_roots` 或已授权的语音/歌唱缓存目录中。建议把待投稿素材集中放到 `data/broadcast/media`。系统只接受支持的本地媒体后缀，并会拒绝目录外文件。

手动发布流程是（自主模式使用已开启的专项权限，不逐条弹出确认）：

1. 创建草稿；
2. 重新读取草稿，检查 `draft_id`、`revision` 和正文摘要；
3. 人工核对版权、标题、封面、标签、分区、原创/转载和来源；
4. 保持 `allow_publish: false` 时完成全部制作检查；
5. 后续真实验证时才临时打开 `allow_publish`；
6. 发布必须携带当前 `revision` 和唯一 `request_key`；同一键不能换参数重放；
7. 仅平台明确返回 ID 时才视为已接受。超时、中断或服务重启后的 `unknown` 结果必须先去 B站创作中心人工核对，禁止自动重发。

动态发布和投稿当前走社区 SDK，不代表已获得 B站官方 OPEN API 权限。正式账号的自动投稿长期应优先迁移到已审核应用及 UP 主授权的官方开放平台。动态自动发布能力尤其不能仅凭社区接口当作稳定承诺。

## 开播与关播

`allow_publish` 同时保护发布草稿、发送弹幕和切换 B站开播状态。打开该开关前必须填写正确的 `room_id` 与 `area_id`。

社区 SDK 的开播响应可能包含 RTMP 密钥。适配层只保留“是否获得推流信息”等非敏感状态，不应把原始响应打印到日志或交给代理。开播成功也不等于 OBS 已经开始推流：必须分别核对 B站直播中心与 OBS 状态。

关播、断线或异常退出后，应同时确认：B站直播间已结束、OBS 已停止推流/录制、弹幕监听已断开。结果不明时不要重复调用开播或投稿。

## 以后进行真实设备与账号验证

本轮只完成制作，不执行以下外部动作。后续由账号持有人在场，按顺序逐项验证并记录实际回执：

1. **离线样片**：VTube Studio 模型、表情、口型、GPT-SoVITS 音频与 OBS 本地录制，不连接 B站。
2. **本机控制**：VTS 首次授权、断线重连；OBS 认证、场景/来源查询、录制开始与停止。此阶段仍不开播。
3. **账号只读**：临时注入 Cookie，仅查询本人账号和直播间状态；确认日志、数据库和错误信息没有泄露凭据。
4. **弹幕监听**：测试直播间手动发少量弹幕，核对事件格式、去重、断线与 `disconnect()`；先不开自动回复。
5. **角色回复**：低流量环境开启合并和自动回复，检查延迟、打断、敏感内容和频率限制。
6. **OBS 推流**：使用测试直播或受限可见范围，人工启动后核对画面、声音、码率和中断恢复。不要把“接口返回成功”当成观众端实际可见。
7. **动态草稿**：先复制最终正文到人工发布页面核对；自动发布只发送一条无敏感信息的测试动态，确认 ID 后立即复核。
8. **投稿草稿**：用短测试视频、已授权封面和明确分区进行一次投稿；在创作中心核对处理状态、版权声明、封面和分P。
9. **异常演练**：发布请求超时、进程中断、Cookie 失效、VTS/OBS 断线时必须进入可解释状态，不自动重发外部动作。
10. **上线前复盘**：关闭测试发布权限，清理测试素材和临时 Cookie，保存不含凭据的验证记录；再决定是否启用正式账号。

## 已知限制

- 尚未完成真实 B站账号、开播、动态或投稿验证。
- 社区 SDK 使用网页登录态与非官方稳定性契约，可能受验证码、风控或接口变化影响。
- `bilibili-api-python 17.4.2` 为 GPL-3.0-or-later；对外分发含该依赖的产品前需单独评估许可证义务。
- VTube Studio/OBS API 返回成功不等于观众端体验已通过，必须录制和观看实际输出。
- 模型、声音、音乐、图片、字体、视频和动作资产的版权由运营者自行核验。
