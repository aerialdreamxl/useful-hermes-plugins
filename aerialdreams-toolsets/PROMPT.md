# 「AerialdreamXL 的 Hermes 工具套组」需求书

版本：v0.9.1（2026-12-08，审计修复批次 F1–F4：字幕凭证隔离/录屏 stop 诚实化/ASR 会话归属/小红书同账号串行）
状态：**已落代码；验收结果见 §12 实施实录**
源码基线：Hermes v0.23.6（install: `D:\01-AI\Hermes-Agent\Data\hermes-agent`，本地 a6d60eda2a），机制锚点均在该树实读验证。

## 0. 变更记录

- v0.9（2026-12-07 电商按平台拆分）：`commerce-read` 改为每个平台一个只读工具，各走 `commerce.<jd|taobao|goofish|liandong>_enabled` 子开关，`group_commerce_enabled` 保留为总闸。新增 `liandong_shop`（链动小铺公开店铺 info/categories/goods，默认注册）；`taobao_shop`、`goofish_search` 为只返回「尚未实现」的占位，默认不注册。工具总数 39→42，默认注册 23→24。
- v0.9.1（2026-12-08 审计修复批次 F1–F4，repair 树）：①B 站字幕下载凭证隔离——匿名/账号字幕路改走 `_fetch_subtitle_json`（HTTPS + B 站域白名单 + 禁重定向 + 不带 Cookie），登录 Cookie 只留在 player API；②录屏 stop 诚实化——确认不了进程退出就保留任务报 `unknown`+警告（下次 stop 重试），非空无 moov 的 MP4 标 `truncated`，不冒充成品；③ASR 任务归属绑定完整 session key——跨会话拿裸 task_id 查询拒绝且不泄内容，重注入只认完整标识逐字相等的 agent（废除冒号尾段匹配）；④小红书同账号跨 worker 有界串行——内存锁+磁盘锁文件双层，等锁超 30 秒响亮拒绝，不同账号互不阻塞。新增 `tests/test_bilibili_subtitle_guard.py`（13 例）、`tests/test_xhs_queue.py`（5 例），`test_screen_record.py` 22→28 例、`test_asr_result_isolation.py` 20→26 例；全量 226 例离线通过（含另路 remotes 修复）。工具面与开关不变。
- v0.1：初稿，B 站拆分 + 单一「搬家合并」路线 + 开放在裁决。
- v0.2：B 站口径钉死为「口径 B——需要登录的才划到 unsafe」；工具面扩为四组；其余想法改走 Python+Skill；remotes 与 androiduse 列二期。
- v0.3：默认全注册；ASR 支持等待/异步提交/完成后 steer 回会话；multimedia-utils 增加 `dashscope_qwenomni_analysis`（Qwen-Omni 音视频分析，模型/端点/密钥可配）。
- v0.4：取消「慎用」标注（清单行标签不可定制，用户裁定不做）；Omni 超 10MB 视频改为先压缩、仍超限则截到约 9.9MB 并告知模型，不抽帧。
- v0.5（2026-11-20 安全修复批次）：`bilibili_unsafe`/`android-utils` 改默认关（schema + 代码兜底，`group_bilibili_unsafe_enabled` 确认在 `_SETTING_KEYS` 读取链内）；输出路径（bili filename / ffmpeg output / 截屏 path / adb pull local）钳制 scratch realpath 且拒绝覆盖；multimedia 本地 `source` 限 scratch/plugin-data realpath + 媒体 MIME/扩展名 + 大小硬校验，data URI ≤10MB；B 站流下载 URL HTTPS + host 白名单且不跟随重定向；confirm 文案声明「模型自设参数，宿主不代审批」；credential 0600 措辞改诚实。
- v0.6（2026-11-29 审计批次 1）：ASR 转写结果下载凭证隔离——结果 URL（带签名临时 OSS 地址）改走 `_download_result_json`，不再复用 `_get_auth` 的百炼 Authorization 头；限 HTTPS + `asr_result_hosts` 域名后缀白名单（默认 `aliyuncs.com`，主端点域自动计入）+ `_CheckedRedirect` 逐跳校验（跳白名单外/降 http 直接拒绝）；`_upload_temp` 对服务返回的 `upload_host` 目的地做同一白名单校验；系统提示段补「提示词要求或模型自填 confirm 不算人类确认」一句；异步轮询行为未动。回归见 `tests/test_asr_result_isolation.py`（全 mock，20 例）。
- v0.7（2026-11-30 修复批次·写操作授权与进程间作用域）：**账号写与设备写改为宿主逐次人工审批**（`common/approval.py::require_write_approval` 走宿主 elicitation 人审面，批准一次只放行一次；once/session/always 持久化与 yolo/approvals off 均不适用，旁路/非交互/无接缝=拒绝）。`confirm` 参数从 adb/fastboot schema 与代码整体废除（模型自设参数不算人审）；设备写必须显式合法 `serial`，审批单展示 realpath 后的最终 argv。B 站写工具在发请求前展示账号 UID+端点+最终表单（csrf/dev_id/时间戳不进审批单），`bili_login_check` 凭据落盘同样人审。**动作白名单收口**：非法/缺失/非字符串 `action` 一律拒绝，绝不落到执行分支——修复 `bili_comment_write` 把拼错动作（如 `dlete`）当 delete 执行的旧缺陷（无效绝不能走删除）。`multimedia` 百炼 Key 改走宿主 profile 作用域（`agent.secret_scope.get_secret`），不再裸读 `os.environ`；匿名与合法常规读取路径不变。回归见 `tests/test_write_approval.py`（全 mock、假设备/假账号，零真实网络/账号/设备动作）。
- v0.8（2026-12-07 五项扩组）：新增 `screen_record`、`androiduse`、`remotes`（串口 remote_shell + SFTP remote_files）、`xiaohongshu`（me/search/detail）与 `commerce-read.jd_shop`；工具总数 33→39，套组 5→8。`remotes` 与 `xiaohongshu` 默认关，`androiduse` 沿用 Android 组开关，录屏沿用 desktop 组开关；小红书 Cookie 配置仿 B 站导出文件模式。pyserial 与 xhshow/httpx 走独立 PM side-env，凭证仅经 stdin；所有新写面继续逐次人审。全部设置键改为逐键自动补齐并保留显式 false/0/空串。

## 1. 一句话定位

一个单体插件包（`aerialdreams-toolsets`），同一 `register(ctx)` 入口注册多个独立 toolset：`bilibili`、`bilibili_unsafe`、`multimedia-utils`、`desktop-utils`、`android-utils`、`remotes`、`xiaohongshu`、`commerce-read`。`bilibili`/`multimedia-utils`/`desktop-utils`/`commerce-read` 默认注册；`bilibili_unsafe`、`android-utils`、`remotes`、`xiaohongshu` 默认关闭（settings 显式打开），每组在 `hermes tools` 清单里独立开关；工具是写死的，变数多的能力交给 Skill + Python。

## 2. 可行性与机制边界（实测锚点）

| 机制 | 源码锚点 | 结论 |
|---|---|---|
| `ctx.register_tool(name, toolset, ...)` 的 toolset 参数可自定 | `hermes_cli/plugins.py:463` | 插件自定套组键合法 |
| 单插件多套组已有先例 | `bili-tools/__init__.py:786`（两组并存） | 被实战验证的形态 |
| 插件套组自动进 `hermes tools` 清单（🔌 前缀） | `hermes_cli/plugins.py:2136`；`tools_config.py:_get_effective_configurable_toolsets()` | 每组独立勾选、独立持久化 |
| 套组解析走注册表合并 | `toolsets.py:363 resolve_toolset()`、`toolsets.py:444 get_toolset_names()` | 组名可当 `platform_toolsets` / `agent.disabled_toolsets` 开关单位 |
| 套组键跨进程持久化 | `hermes_cli/plugins.py:1736-1751`、`config.yaml:known_plugin_toolsets` | CLI 冷启动可渲染清单 |
| `agent.steer(text)` 可向会话注入一段 steer 文本 | `tui_gateway/methods_tools.py:_cmd_steer`；`agent_runtime_helpers.apply_pending_steer_to_tool_results` | 异步任务完成后可把结果送回原会话（空闲会话在下一轮消化） |

边界条件：

1. manifest 无 `toolsets:` 声明字段（`plugins_manifest.py:32`），分组只由运行时 `register_tool` 决定；`provides_tools` 逐工具声明。
2. 同名工具跨组注册会被硬拒（`tools/registry.py:777`）；unsafe 变体必须换名，不能两组同名。
3. **套组行标签不可单独定制**：`get_plugin_toolsets()` 的标签由 key 自动生成（`🔌 + key.title()`），描述取插件 manifest description（所有组共用）；插件 API 没有单组备注接口。用户裁定：不做「慎用」标注。
4. memory provider / model provider 类插件不能被本套组收编（独立扫描器，机制不允许）。
5. `requires_plugins` 仅为装载顺序 + 建议性依赖；本包合并实现后不依赖它。
6. 部署位决定配置键：必须放 `$HERMES_HOME/plugins/aerialdreams-toolsets/` 顶层；放 `custom-plugins/` 下会得到带前缀的 path-derived key，`plugins.entries.<id>` 查找落空。

## 3. 已冻结的决策

| 编号 | 决策 | 结果 |
|---|---|---|
| D1 | 形态 | 单体 agent-side 插件，`kind: standalone`，一个 `register(ctx)` 注册 N 个 toolset |
| D2 | B 站拆分口径 | 2026-12-06 修订为「普通=公开读取 + 可选账号纯读取；unsafe=扫码/高清/账号写入」。匿名可达能力仍可无 Cookie 使用 |
| D3 | B 站工具归属 | 2026-12-06 修订：普通组含匿名读取与三个账号纯读取（动态/历史/AI 字幕）；unsafe 留扫码、高清及写操作。Cookie 路径与 unsafe 开关分离 |
| D4 | 新工具组 | `multimedia-utils`、`desktop-utils`、`android-utils` 已制作；v0.8 增 `remotes`、`androiduse`、`screen_record`、`xiaohongshu`、`commerce-read` |
| D5 | 合并原则 | 同一底层能力的多动作合并成一个工具（action 参数），不拆微工具 |
| D6 | 其他想法 | image/pdf/docx/xlsx/yt-dlp/qr/系统监控等一律走 Python + Skill，不进工具面 |
| D7 | bili 实现归属 | 整体搬运自 bili-tools（函数级移动，不重写 handler），旧插件 disable → `_attic/` 退场 |
| D8 | 部署位 | `$HERMES_HOME/plugins/aerialdreams-toolsets/`（顶层，非 custom-plugins/） |
| D9 | 注册与闸门 | 低风险组默认注册；`bilibili_unsafe`/`android-utils`/`remotes`/`xiaohongshu` 默认关（settings 显式打开）；不做「慎用」标注（见 §2 边界 3） |
| D10 | 依赖策略 | 主体 stdlib-only；ffmpeg/adb/fastboot/sftp 走系统程序；pyserial 与 xhshow/httpx 例外进独立 PM side-env，首次调用才创建；ASR/Omni 用 stdlib urllib |
| D11 | ASR 异步 | 同步/异步自动选路；`wait_seconds` 可等（默认 300，上限 1800）；超时返回 task_id；后台完成后 `agent.steer()` 把结果送回原会话 |
| D12 | Omni 分析 | 新增 `dashscope_qwenomni_analysis`：音视频 + 自定义 prompt 交给可配置的 Qwen-Omni 模型，返回完整分析文本 |
| D13 | Omni 超限 | 本地文件 >10MB：先 ffmpeg 压缩（降码率/分辨率）再试；仍超限则截到约 9.9MB 的位置，并在结果里明确告知「已截断、剩余未分析」；不抽帧 |

## 4. 包结构

```
aerialdreams-toolsets/
├── plugin.yaml          # name/version/description/kind: standalone
│                        # provides_tools: 全集（含默认关闭的 unsafe 工具，照常声明）
│                        # config_schema: 各组开关 + ASR/Omni/路径设置
├── __init__.py          # register(ctx)：读 settings → 按组注册 TOOL_DEFS
├── groups/
│   ├── bilibili.py          # 读组（公开匿名）
│   ├── bilibili_unsafe.py   # 登录/写组
│   ├── multimedia.py        # ffmpeg + dashscope_asr + dashscope_qwenomni_analysis
│   ├── desktop.py           # clipboard + screenshot
│   ├── desktop_record.py    # 按需限时录屏
│   ├── android.py           # androidadb + androidfb
│   ├── android_use.py       # androiduse：tap/swipe/text/key/dump
│   ├── remotes.py           # 串口 remote_shell + SFTP remote_files
│   ├── xiaohongshu.py       # 小红书只读 me/search/detail
│   ├── commerce.py          # 电商各平台开关 + 京东公开店铺首页 + 淘宝/闲鱼占位
│   └── liandong.py          # 链动小铺公开店铺档案/分类/在售列表
└── README.md
```

注册约定：
- 每组一个模块、一张 `TOOL_DEFS` 表（沿用 bili-tools 的 `(name, toolset, handler, props, required, desc)` 六元组），注册循环收在 `__init__.py`。
- 子模块用 `from .groups.bilibili import TOOL_DEFS` 式相对导入（`from . import x` 在包加载形态下会哑弹）。
- handler 内对三方依赖一律惰性导入；缺依赖返回带安装指引的错误串，不抛异常进会话。
- 某组 import 失败 → 该组跳过 + `logger.error` 点名，其余组照常注册（组粒度 fail-open）。

## 5. 工具面（v1）

### 5.1 `bilibili`（公开读取 + 可选账号只读）

| 工具 | 状态 | 说明 |
|---|---|---|
| `bili_search` | 迁入 | 关键词检索；新增 `type` 参数（video/user/bangumi） |
| `bili_video_info` | 迁入 | 视频元数据（分P/cid/stat） |
| `bili_comments` | 迁入 | 顶层评论读取 |
| `bili_danmaku` | 迁入 | 弹幕读取 |
| `bili_subtitle` | 迁入 | 匿名 CC 字幕；subtitle_url 下载走独立闸（HTTPS+B 站域白名单+禁重定向+不带 Cookie，v0.9.1） |
| `bili_download` | 迁入 | 匿名画质上限下载；新增 `audio_only` |
| `bili_user_info` | 新增 | UP 资料卡（昵称/粉丝/简介/作品数） |
| `bili_user_videos` | 新增 | 按 UP 拉作品列表（分页/排序） |
| `bili_hot` | 新增 | 热门榜/分区排行 |
| `bili_recommend` | 新增 | 默认匿名主页推荐；配置 `bilibili.cookie_json_path` 后为账号个性化推荐；`fresh_idx` 换一批 |
| `bili_comment_replies` | 新增 | 楼中楼（某评论下回复） |
| `bili_related` | 新增 | 相关推荐视频 |
| `bili_collection` | 新增 | 合集/系列视频列表 |
| `bili_dynamic` | 换组 | UP 动态；账号 Cookie 只读 |
| `bili_history` | 换组 | 播放历史；账号 Cookie 只读 |
| `bili_subtitle_ai` | 换组 | 登录后 AI 字幕；账号 Cookie 只读；字幕下载与匿名路同闸（不带 Cookie，v0.9.1） |

### 5.2 `bilibili_unsafe`（需要登录）

| 工具 | 状态 | 说明 |
|---|---|---|
| `bili_login` / `bili_login_check` | 迁入 | 扫码登录 + 轮询；凭据落 `plugins-data/aerialdreams-toolsets/credential.json` |
| `bili_download_hd` | 新增 | 登录后 1080P+/4K |
| `bili_interact` | 新增 | `action=like/unlike/coin/fav/triple`（合并） |
| `bili_dm` | 新增 | `action=send/list`（私信合并） |
| `bili_comment_write` | 新增 | `action=post/delete`（替代旧 `bili_comment_post`，合并） |
| `bili_danmaku_post` | 迁入 | 弹幕发送 |
| `bili_fav` | 新增 | `action=folders/list/add/remove`（收藏夹合并） |
| `bili_watch_later` | 新增 | `action=list/add/remove`（稍后再看） |
| `bili_follow` | 新增 P2 | 关注/取关 |

### 5.3 `multimedia-utils`

| 工具 | 说明 |
|---|---|
| `ffmpeg` | `action=probe/convert/trim/mux/extract_audio/extract_frames/thumbnail/burn_subtitle/gif`；输入统一绝对路径（媒体扩展名 + 2GB 大小硬校验）；输出钳制在 scratch realpath 范围内且默认拒绝覆盖，`output`/`filename` 只能落在 scratch 内 |
| `dashscope_asr` | `action=transcribe/status/result`；短音频走 `qwen3-asr-flash`（同步，本地 base64 / URL），长音频走 `qwen3-asr-flash-filetrans`（异步）；本地 `source` 限 scratch/plugin-data realpath 范围 + 媒体扩展名/MIME + 100MB 硬校验；`wait_seconds`（默认 300，上限 1800）内轮询，超时返回 task_id 并后台继续；完成时 `agent.steer()` 把结果送回原会话。任务归属绑定完整 session key（v0.9.1）：`status`/`result` 只允许归属会话查询，跨会话拿裸 task_id 拒绝且不泄内容；重注入只认完整标识逐字相等的 agent |
| `dashscope_qwenomni_analysis` | 音视频交给可配置的 Qwen-Omni 模型分析：`source`（scratch/plugin-data 内本地路径、http(s) URL 或 ≤10MB data URI）、`prompt`（自定义，必填）、`model`（默认取 settings）；本地 base64 <10MB 直接传；超限先用 ffmpeg 压缩（降码率/分辨率）再试，仍超 10MB 则截取到约 9.9MB 的位置并把「已截断、后续未分析」告知模型；返回完整分析文本 + usage |

### 5.4 `desktop-utils`（Windows）

| 工具 | 说明 |
|---|---|
| `clipboard` | `action=read/write`，文本剪贴板；PowerShell `Get-Clipboard/Set-Clipboard` |
| `screenshot` | `target=full/region/window`；输出 PNG 到 scratch，返回路径（供 `vision_analyze`） |
| `screen_record` | `action=start/stop/status`；ffmpeg gdigrab 全桌面按需录制，默认 10fps/60 秒、上限 30fps/300 秒，`-t` 硬超时；输出 MP4 到 scratch，单任务、拒绝覆盖、后台回收。stop 只报确认过的状态（v0.9.1）：确认不了退出保留任务报 unknown+警告（下次 stop 重试），非空无 moov 的 MP4 标 truncated |

隐私约束：工具只在显式调用时动作，不后台抓取；截图与录屏默认只存 scratch，不做常驻锁窗陪看。

### 5.5 `android-utils`

| 工具 | 说明 |
|---|---|
| `androidadb` | `action=devices/shell/push/pull/logcat/screenshot/install/uninstall/props/am/pm`；exec 返回 stdout+exit code |
| `androidfb` | `action=devices/flash/reboot/oem`；**写操作需显式 `serial` + 宿主逐次人工审批**（confirm 废除；flash 仍必须显式 `partition`+`image`），无默认目标 |
| `androiduse` | `action=tap/swipe/text/key/dump`；所有动作显式 `serial`，输入动作复用现有设备写审批；dump 优先只读 `/dev/tty`，文本围栏；不重复 screenshot，不做自动循环 |

### 5.6 `remotes`（默认关）

| 工具 | 说明 |
|---|---|
| `remote_shell` | `action=ports/read/write`，仅串口；每次调用打开后关闭，不留持久句柄；write 把最终端口/波特率/命令交逐次人审；返回最多 64KiB；pyserial 在独立 PM side-env |
| `remote_files` | `action=list/get/put/mkdir/rm`，系统 OpenSSH SFTP；BatchMode=yes、StrictHostKeyChecking=yes；get 钳制 scratch，put 限 scratch/plugin-data；put/mkdir/rm 把最终 argv 与 batch 交逐次人审 |

普通一次性 `ssh/scp` 继续走宿主 terminal，不重复造壳；不实现 Telnet 或持久 SSH 会话。

### 5.7 `xiaohongshu`（默认关）

| 工具 | 说明 |
|---|---|
| `xhs` | `action=me/search/detail`，只读；`xiaohongshu.cookie_json_path` 仿 B 站导出文件配置；xhshow/httpx 在独立 PM side-env，Cookie 仅经 stdin；跨调用 4–9 秒随机间隔，page≤2、page_size≤20；detail 必须带 `xsec_token`；不提供评论、创作者主页或写操作。同账号跨 worker 有界串行（v0.9.1）：内存锁+磁盘锁文件双层，等锁超 30 秒响亮拒绝，不同账号互不阻塞 |

### 5.8 `commerce-read`

每个平台一个只读工具，各走 `commerce.<平台>_enabled` 子开关；`group_commerce_enabled` 是总闸。

| 工具 | 默认 | 说明 |
|---|---|---|
| `jd_shop` | 注册 | `action=homepage`，已知京东店铺 ID 的公开首页；stdlib HTTPS、无 Cookie、不跟重定向、不执行脚本、最多 2MB；只返回店名和首页可见商品链接，不承诺搜索/详情/全店目录/资质 |
| `liandong_shop` | 注册 | 链动小铺公开店铺接口（`wzyp.cn`），按店铺 token：`info`（店名/公告描述/销量/保证金/各货架数量/开店时间）、`categories`（货架类型 `card/article/resource/equity`）、`goods`（须带真实分类 ID，每页≤100）。匿名 POST、不跟重定向、最多 2MB；店铺联系方式不返回；调用间隔≥1 秒加随机延迟，403/429/5xx 后 30 分钟内不再请求；平台文本一律围栏 |
| `taobao_shop` | 不注册 | 占位：调用只返回未实现的原因（匿名搜索与详情被登录/风控拦截）和接入前提，不发请求 |
| `goofish_search` | 不注册 | 占位：同上 |

## 6. 开关与默认值

| toolset | 默认 | 闸门 |
|---|---|---|
| `bilibili` | 注册 | `group_bilibili_enabled` 可关；`bilibili.cookie_json_path` 只提供账号只读能力 |
| `bilibili_unsafe` | **默认关**（`bilibili.unsafe_enabled` 显式开） | 嵌套开关进 `_SETTING_KEYS`；填写 Cookie 不会自动注册 unsafe |
| `multimedia-utils` | 注册 | settings 可关；ffmpeg 缺失时工具自报错，组不关 |
| `desktop-utils` | 注册 | settings 可关；显式调用才动作 |
| `android-utils` | **默认关**（settings 显式开） | 组默认关是第一道闸门；设备写（含 androiduse 的 tap/swipe/text/key）逐个走宿主真实人审（confirm 已废除，模型自设参数不算人审；无人审接口/旁路=拒绝），动作必须显式 `serial` |
| `remotes` | **默认关**（`group_remotes_enabled` 显式开） | 串口写与 SFTP put/mkdir/rm 逐次人审；无交互式密码 |
| `xiaohongshu` | **默认关**（`group_xiaohongshu_enabled` 显式开） | 只读；需账号 Cookie 配置，填写 Cookie 不触发其他组 |
| `commerce-read` | 京东与链动小铺注册；淘宝/闲鱼占位不注册 | `group_commerce_enabled` 总闸；`commerce.<平台>_enabled` 逐平台；纯公开读取，无账号、无浏览器 |

上下文成本：全注册 42 个工具（bilibili 16 + unsafe 10 + multimedia 3 + desktop 3 + android 3 + remotes 2 + xiaohongshu 1 + commerce 4）；默认注册 24 个（普通 B 站 16 + multimedia 3 + desktop 3 + commerce 2）。如工具面过大，可在 config `tools.tool_search.defer` 里把低频工具延迟加载（用户的配置动作，插件不代劳）。

## 7. 依赖与运行时事实（实测）

- ffmpeg/ffprobe：ffmpeg 9.x（win32-x64）目录已在 PATH。
- adb/fastboot：本机 platform-tools 目录已在 PATH（adb 37.x）。
- ssh/scp/sftp：系统 OpenSSH 已在 PATH；`remote_files` 依赖其 BatchMode 与 StrictHostKeyChecking=yes。
- pyserial 3.5：不在 Hermes venv，只在 PM side-env `environments/aerialdreams-serial`（首次串口调用才创建）。
- xhshow 0.2.0 + httpx：不在 Hermes venv，只在 PM side-env `environments/aerialdreams-xhs`（首次小红书调用才创建）；worker 用 `-I` 启动，环境变量只放行白名单，凭证仅经 stdin。
- 运行时解释器：`$HERMES_HOME/tools/python-3.14.x/python.exe`，已带 `PIL`、`pptx`、`qrcode`、`requests`；**无** `pypdf/docx/openpyxl/numpy/yt_dlp`。
- 百炼 ASR：`qwen3-asr-flash`（同步，OpenAI 兼容 + DashScope 同步）与 `qwen-audio-3.1-asr-flash-filetrans`（DashScope 异步，可配置）；`.env` 有 `DASHSCOPE_API_KEY`。
- 百炼 Omni：`qwen3.8-omni-flash`（文本输出，默认；默认开启思考模式）、`qwen3.5-omni`（语音输出）；兼容模式 base_url 建议业务空间域名 `https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1`，回退 `https://dashscope.aliyuncs.com/compatible-mode/v1`。
- Omni 输入限制：本地 Base64 音频/视频编码后必须 <10MB；公网 URL 音频/视频（3.8-flash/3.5 系列）不超过 2GB、最长 3 小时；`qwen3-omni-flash` 为 100MB/20 分钟。
- Omni 超限策略（v0.4）：本地文件先用 ffmpeg 压缩（目标 <9.9MB，按码率/分辨率/时长迭代）；压不下去就按 9.9MB 边界截断，返回结果里明确告知「视频已截断至约 N 秒，剩余部分未分析」；不抽帧。
- PowerShell 可用（clipboard/screenshot 走它）。

## 8. 迁移与切换门禁（bili-tools → 套组）

1. 开发目录先跑 `hermes plugins validate <dev-dir>`（免部署 15 项门禁）。
2. 旧 bili-tools 退场：`hermes plugins disable bili-tools`（趁目录在）→ 目录整体移出扫描根进 `_attic/`（根内 `.bak` 会被发现器抢先解析）→ 套组包部署顶层 → enable。
3. config.yaml `plugins.disabled:` 旧名幽灵条目手工清掉（**用户本人动作**，我给逐行 diff）。
4. 门禁表：

| 指标 | 门槛 | 验证 |
|---|---|---|
| 工具数 | bare doctor：全套组工具全注册（含 unsafe，因默认注册） | `hermes plugins doctor` 对数 |
| 旧插件零残留 | `plugins list` 无 bili-tools；`bili_search` 真实返回 | 新会话实跑一发 |
| 清单渲染 | `hermes tools` 出现各组 🔌 行；勾选持久化 | 人工 + grep config |
| 顶层键生效 | `plugins.entries.aerialdreams-toolsets.settings` 被 `ctx.get_config` 读到 | 插件自检日志 |

回滚：套组目录移回 `_attic/`，bili-tools 复原 enable；两侧不共享数据。

## 9. 待裁决（冻结前只剩这些）

| 编号 | 问题 | 我的建议 |
|---|---|---|
| 9.1 | Omni 默认模型是否用 `qwen3.8-omni-flash`（settings 可改） | 是；模型/端点/密钥全走 settings |
| 9.2 | 全注册后工具面约 39 个，是否现在就 defer 一部分低频工具 | 先全开观察，必要时由用户配 `tools.tool_search.defer`；默认注册 23 个 |
| 9.3 | `remotes` 默认注册还是默认关 | 已裁决：默认关（有设备/远端写面，逐次人审） |

## 10. 非目标（明确不做）

- 不收编 memory provider / model provider 类插件。
- 不注册 toolset 别名、不碰 `registry.register_toolset_alias`、不 override 内置工具。
- 不做 image/pdf/docx/xlsx/yt-dlp/qr/系统监控等工具（走 Skill + Python）；ComfyUI 同理不进套组（现有 comfyui 技能覆盖，图像工作流走 Python+Skill）。
- 不实现 Telnet、持久 SSH 会话、持久串口句柄；一次性 ssh/scp 走宿主 terminal。
- 小红书不做评论、创作者主页、裸 note_id 详情和任何写操作。
- 京东不做关键词搜索、商品详情、购物车/下单；淘宝与闲鱼目前只有占位；链动小铺不做店铺搜索（平台无公开目录）、联系方式、下单、支付与库存锁定；带登录态的电商能力一律不进本套组。
- 不做「慎用」标注（套组行标签不可定制）。
- 不新建 cron、不写扫描根内备份目录。
- 不改 bili handler 行为语义（等价搬运；新增能力另算）。

## 11. 验收标准

1. `hermes plugins validate <dev-dir>` 无 FAIL、无本可避免的 WARN。
2. 部署 + enable + **整进程重启**后：新会话 `bili_search` 真实返回 BV 号；`bili_download` 匿名路径可下；`ffmpeg(probe)` 对下载文件返回时长/码率。
3. `bilibili_unsafe` 已注册；关闭该组后 `bili_login` 不在工具面；开启后扫码登录成功。
4. `dashscope_asr` 短音频同步返回带时间戳文本；长音频 `wait_seconds=5` 返回 pending，后台完成后 `steer` 文本出现在原会话（或下次交互时可见）。
5. `dashscope_qwenomni_analysis` 对一段本地短视频返回完整分析文本；对超 10MB 视频先压缩、仍超限则截断到约 9.9MB 并在结果里明确告知截断位置。
6. `clipboard(read)` 返回当前剪贴板文本；`screenshot(full)` 落盘 PNG 且 `vision_analyze` 可读。
7. `androidadb(devices)` 列出已连设备；无设备时返回空列表不报错。
8. 断 settings 文件：默认档注册读组、不炸会话，一行 WARN。
9. `screen_record(start)` 在硬超时前 `stop` 得到 scratch 内 MP4，`status` 显示 ended；超限 fps/duration 参数被拒。
10. `androiduse(dump)` 列出可点击节点；`tap/swipe/text/key` 无审批被拒，审批通过后发一条 `input` 命令。
11. `remote_shell(ports)` 列串口；`write` 无审批被拒；`remote_files(list)` 需已登记主机密钥，put/mkdir/rm 无审批被拒。
12. `xhs(me/search/detail)` 在隔离环境内用账号 Cookie 返回登录账号信息/搜索结果/详情；缺 Cookie 或缺 `xsec_token` 明确报错。
13. `jd_shop(homepage)` 对已知店铺 ID 返回店名与商品链接；非法 ID、跳转、超 2MB 被拒。

## 12. 坑位记录

（实现阶段追加，格式：现象 / 根因 / 规避）

预判条目（来自既有实测，届时逐条兑现）：
- 扫描根内 `.bak` 抢解析；custom-plugins 前缀键静默落空；长驻进程热载假象（对 CreationDate）；包加载形态 `from . import` 哑弹；gated 工具 bare-doctor WARN 属预期；adb 多设备时必须 `-s serial`；ffmpeg dash 合并需同时取 video+audio 轨；PowerShell 输出编码（UTF-8 声明）。
- Omni 本地 Base64 <10MB 硬限；超限先压缩、仍超限按 9.9MB 截断（不抽帧）；`qwen3-omni-flash` 与 3.8-flash 的时长/体积上限不同。
- `agent.steer()` 注入空闲会话后会等到下一轮才被消化（源码注释明示），不是即时弹窗。
- 套组行标签由 key 生成，插件改不了。

### 实施实录（2026-11-08 凌晨，已于部署副本实测）

- **ASR 同步 400**：`qwen3-asr-flash` 是专用 ASR 任务，`content` 里只能有 `input_audio`，且 `input_audio` **不能带 `format`**；带文本 part 或 format 都返回 `400 dedicated task asr does not support this input`。语言走 `asr_options={"language":"zh"}`（实测 200）。同步不返回时间戳。
- **UP 作品列表匿名风控**：`x/space/wbi/arc/search` 无登录态稳定 `-352/-799`（带 buvid3、dm_img_* 也一样）。已改为：先试 space，失败回退「按 UP 名搜索 + author 过滤」，返回 `source:"search_fallback"` 并在 `note` 说明结果不全。
- **空间动态必须登录**：匿名 wbi 请求偶发 code 0 但 items 空，多数直接 `-352/412`。已把 `bili_dynamic` 移入 `bilibili_unsafe`，`_ck()` 自动补 buvid3（`x/frontend/finger/spi`）。
- **`x/player/wbi/v2` 必须签名**：匿名 `bili_subtitle` 原先未带 `w_rid/wts`，返回「无字幕」是被接口拒绝。已改为 `wbi_sign({bvid,cid})`。
- **弹幕发送端点**：`x/v2/dm/web/submit` + `c` 参数不适用于网页端；改为 `x/v2/dm/post`，字段 `type=1, oid=cid, bvid, progress(ms), color, fontsize, pool, mode, plat, csrf`。
- **历史接口形状**：`x/v2/history` 的 `data` 可能是 list 也可能是 `{list:...}`，作者字段是 `author_name` 而非 `owner.name`；已兼容两种。
- **QR 码依赖陷阱**：`qrcode`/Pillow 只存在于 PM venv（靠 PYTHONPATH 注入），真实 `python -I` 下 `ModuleNotFoundError`。已内置 Nayuki `qrcodegen.py`（MIT）+ 纯 stdlib PNG 编码器 `common/qr.py`，`-I` 下实测可生成 780B PNG。
- **截屏依赖陷阱**：同上，`-I` 下无 Pillow。已改为 PowerShell + `System.Drawing`（`common/screenshot.ps1`，先 `SetProcessDPIAware()`），实测 full 3072×1920、region、window 均通过；Pillow 仅兜底。
- **Omni 音频 URL 的 format**：不能写死 `wav`，按 URL 路径扩展名推断；本地压缩后按产物扩展名推断。
- **嵌套部署的 doctor 键**：`custom-plugins/aerialdreams-toolsets` 的 doctor 必须传带前缀的 id（裸名会报 not found），但 `plugins.enable` 仍用裸名。settings 读取已加裸名/前缀双键兜底。
- **Omni 压缩/截断实测**：23.9MB 720p 视频压到目标内并正常分析；把 `omni_max_file_mb` 调到 0.05 时触发截断分支，返回 `note="已截断到约 3.1 秒（0.05MB 上限）"`，未抽帧。
- **覆盖边界**：账号登录与主页推荐已用导出 Cookie 实测；赞币藏/私信/评论/弹幕/关注等写操作仍未做真机写请求，收藏夹与历史读取未逐条实测。`bili_collection` 已用 season 2046621 实测通过。
- **主页推荐匿名实测（2026-12-06）**：`x/web-interface/index/top/feed/rcmd` 与 wbi 路径都能在零 Cookie、未签名时返回视频；实现采用较短的非 wbi 路径。`ps=1/12/30` 均按数返回，两个 `fresh_idx` 各取 12 条时零重复。非 `goto=av` 卡片须过滤；匿名结果不等于登录账号的个性化首页。
- **账号配置与换组（2026-12-06）**：新增 `bilibili.cookie_json_path`（只读 Cookie-Editor/list/mapping/cookie-string，显式路径失效不回落）和 `bilibili.unsafe_enabled`（默认 false，唯一 unsafe 注册开关）。动态/历史/AI 字幕移入普通组，普通/unsafe=16/10，默认注册 21。真实导出文件登录与账号推荐调用通过；37 个离线测试全绿。
- **Cookie 相对路径（2026-12-07）**：`cookie_json_path` 先展开环境变量与 `~`，绝对路径原样使用，相对路径以 `HERMES_HOME` 为基准，不再依赖进程工作目录。新增相对路径加载与绝对路径回归测试，38 个离线测试通过。
- **五项扩组实测（2026-12-07，v0.8）**：`screen_record` 真实录制 1 秒得到 3072×1920/5fps 的 H.264 MP4（614807 字节，落在 scratch 内），越界路径被拒，启动后立即 stop 不留空文件；`jd_shop` 对两个已知罗技店铺返回店名与 56/46 条商品链接（与 2026-11-25 调查记录一致）；`xhs(me)` 用现有小号 Cookie 经隔离环境返回账号信息，返回内容不含任何 Cookie 值。`androiduse`、`remote_shell`、`remote_files` 无硬件与主机，只有 mock 覆盖。全量离线测试 165 例通过，`hermes plugins validate` 通过。
- **xhshow 版本钉错**：worker 照抄登录态探测脚本 `probe_v3.py` 的调用（`sign_headers_get/post`、`get_search_id`），版本却按早先「只验签名」那一轮的记录钉成 0.1.0；0.1.0 没有这三个方法，mock 测试全绿但真环境必然 `AttributeError`。改为 0.2.0（探测脚本所在环境实测的版本），并在真环境核对三个方法的签名。
- **隔离环境沿用旧依赖**：公共 `environment_interpreter` 原先只要环境存在就直接返回，不比对依赖清单，改版本号不会触发重建。改为读取环境的 `active.json` 比对依赖清单，不一致时交给宿主新建一代。小红书组原先 `allow_install=False`，与文档「首次调用才创建」不符，已与串口组统一为按需创建。
- **测试运行方式**：离线测试必须用 Hermes 自己的运行环境并带上 Hermes 源码目录；便携版 Python 缺 `ruamel`，不带源码目录则找不到 `tools`/`agent` 包，两种情况都会成批报导入错误，与插件代码无关。
- **电商按平台拆分与链动小铺接入（2026-12-07，v0.9）**：`commerce-read` 改为逐平台开关，新增 `liandong_shop`，淘宝/闲鱼为占位。真机对一家在营店铺跑通 `info`（店名、累计销量 187774、保证金 100、各货架数量、开店时间）、`categories`（`card` 类型 12 个分类）和 `goods`（一个分类共 16 件、取一页 3 件）；对不存在的 token 返回「店铺链接不存在」。实现时对照店铺前端代码确认了两个之前记录里没有的必填项：分类与商品列表都要带货架类型 `goods_type`（取值 `card/article/resource/equity`），`goods` 的分类 ID 传 -1 得到空列表。全量离线测试 185 例通过，`hermes plugins validate` 通过。
- **限流冷却只在本进程内生效**：Hermes 重启后冷却计时清零；冷却期间换用浏览器等其他方式访问同一站点仍可能加重封禁。

### 审计修复坑账（2026-12-08，v0.9.1，F1–F4，repair 树）

- **字幕 URL 是不可信输入（F1）**：`subtitle_url` 由上游 player API 下发，旧实现把带登录 Cookie 的请求头直接用于该 URL 的下载——上游返回意外目标即 Cookie 外泄。修法：下载一律不带 Cookie，HTTPS + 与流媒体下载同一份 host 白名单（`common/util.py::_BILI_DOWNLOAD_HOSTS`，不凭记忆发明域名），`_NoRedirect` 禁跟随 + 最终 URL 复核。坑：白名单校验函数 `validate_bili_download_url` 已存在于 common/util.py，复用它而不是另写一套；匿名路 `_parse_sub_body` 与账号路 `_subtitle_ai` 必须同改，只改一处会留半个洞。
- **stop 的「确认退出」与「删任务」必须同真同假（F2）**：旧实现 force-kill 后无论 kill 异常还是第二次 wait 超时都删任务报 running=false，属假 stopped。修法：`exited` 标志只在 poll() 拿到非 None 退出码时置真；确认不了就保留任务、报 `status:"unknown"`+`running:true`+警告，下次 stop 重试。坑：①基线测试 `test_stop_kills_after_bounded_wait` 原断言 `_TASKS=={}` 编码的正是这个 bug 契约，修复后必须同步改断言（保留任务+unknown），其余 21 条基线契约不动；②MP4 完整性粗校验用「文件里找 moov box」，测试夹具别用 `b"partial-no-moov"` 这种字面含 "moov" 的字节串（会假阳性），用真实 ftyp 头+填充；③FakeProc 的 terminate/kill 会立刻置 returncode，模拟「kill 后仍不退出」必须同时覆写 kill 不置 returncode，否则测不到 unknown 分支。
- **session key 尾段匹配是串台洞（F3）**：key 形如 `<ns>:<platform>:<chat_type>:...:<user>`，尾段常是 user id；两个会话尾段相同，旧 `_norm` 尾段匹配就把 A 的转写完成 steer 进 B 的 agent，裸 task_id 还能跨会话查任意结果。修法：任务表加 `_TASK_OWNER`（task_id→完整 key），提交/轮询/后台落表都绑归属；`status`/`result` 先验归属，跨会话直接 err、不轮询不泄内容；`_live_agent` 改完整标识逐字相等。坑：①`_tasks_put` 的 owner 参数只在非空时覆盖既有归属，后台线程不带 owner 更新结果不会把别人的任务认领走；②`_watch_task` 的 done/failed/timeout 三处落表都要带 owner，漏一处该任务就变「无主」可被任意会话查；③测试里 patch `_TASKS`/`_TASK_TS` 时必须连 `_TASK_OWNER` 一起 patch，否则归属表跨用例残留。
- **同账号并发风暴要用双层锁（F4）**：旧实现每次子进程调用各自读 Cookie、各自 sleep，同账号多个 worker 同时打平台。修法：组层按账号指纹（web_session+a1 的 sha256 前 16 位）上进程内 threading.Lock + plugin-data 磁盘锁文件（O_EXCL 原子创建）双层锁，等锁超 LOCK_TIMEOUT=30s 响亮拒绝；worker 结束/异常都在 finally 释放，崩溃残留锁超 180s 按陈旧回收。坑：①锁必须在 `_validate`/`load_cookies` 之后才抢——参数错误/缺 Cookie 不该占锁；②磁盘锁文件只写 pid+时间戳，绝不写 Cookie；③worker 以 -I 独立进程运行、一次调用一个进程，进程内节流账本跨调用天然清零，别在 worker 里造「跨调用 sleep 账本」去和假 sleep 测试夹具较劲（本次实测：`_rate_wait` 的 4–9s 随机间隔契约由组层串行保证即可，worker 侧保留原 `_rate_wait` 不动，另加 `_cookie_fingerprint` 助手供按键复用）；④不同账号必须互不阻塞，测试用「第二个账号的 worker 能否立刻启动」断言，别用墙钟等待时长（会被第一个账号的占位时长污染）。
- **离线测试运行器**：每轮新建空 HOME（HERMES_HOME/HOME/USERPROFILE/TMP/TEMP/TMPDIR 同指），PYTHONUTF8=1，PYTHONPATH=宿主源码;树根，audit hook 禁一切非 loopback socket；解释器用 PM venv 的 python.exe 一律 -B。RED 必须在 before 冻结副本上真实跑红再改源码，GREEN 后全量 discover 复核（含另路已改的 test_remotes.py）。
---

## 脱敏记录（公开版，2026-11-10）

本版由私有母版脱敏生成，除下列各项外与母版逐行一致：

- 称呼统一：「主人」→「用户」（全部；母版为用户对助手的称呼，无技术含义）。
- 本机工具链绝对路径（8 节实测环境：ffmpeg / platform-tools / 运行时解释器）→ 泛化为 PATH / `$HERMES_HOME/tools` 表述；版本号保留。
- 配置动作归属（8 节：`plugins.disabled` 幽灵条目清理）保留「用户本人动作」纪律，仅换称呼。
- 实测记录（含 season id、视频体积、二维码字节数）均为公开可复验数据，保留。
