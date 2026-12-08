# web-bingsearch — Bing HTML 直采搜索后端（v1.5）

把 **Microsoft Bing 的公开搜索结果页**（`cn.bing.com/search`，纯 HTML）直接转化为 Hermes 的原生搜索后端：无 API Key、无第三方聚合、零账号——发请求拿结果，纯白嫖路线。

注册为 web search provider（`ctx.register_web_search_provider`），同时支持 **search** 和 **extract** 两个原生工具面。

> 诚实声明：Bing 对这个免登录入口有反爬蜜罐（内容降级、频率墙、验证码），本插件内置了缓解手段，但**质量不如官方 API 类后端**。适合作为零成本兜底，不适合当主力。主力推荐隔壁 web-dashscope。

## 版本沿革

- **v1.0**（2026-08-31）：RSS 通道 + 三档截词阶梯。RSS 蜜罐静默降级（垃圾长得像真结果），已弃。
- **v1.2**（2026-10-02）：纯 HTML 通道，不截词。源码随开发目录删除丢失，架构从记录还原。
- **v1.3**（2026-11-12）：还原 v1.2 架构 + 三目标升级（客户端选型/伪装层/跨变体解析器）+ 子进程隔离 + settings 开关。v1.0 的 RSS 函数全部保留在源码但不接线。
- **v1.3.1**（2026-11-12 晚）：质量实测驱动的蜜罐回退大修——CJK 边界分词+品牌型号合并（RTX 5090→RTX5090）、纯中文长句前3字兜底候选、高置信度垃圾判定器（标识符全灭/覆盖率<1/3）、选词逆长度评分。回退默认改为开。8 查询出厂实测 48/68 相关、6/8 真结果（v1.3 默认仅 12/70）。
- **v1.4**（2026-11-16）：安全与健壮性收口——extract 通道也进子进程隔离（原先只有 search 隔离，一个卡死的 URL 能冻住网关）、extract 入口加 scheme/私网校验（SSRF 闸）、零命中从"静默成功空表"改为 `success:false`（可用 `allow_empty` 回退）、显式 `0` 超时不再被 `or default` 吞掉、结果缓存读改写同锁、容量闸改 while 收敛。
- **v1.5**（2026-11-29 审计修复）：SSRF 闸 fail-closed + DNS 地址钉定——域名解析失败/超时不再放行（老逻辑 gaierror→判公网，等于"判不了=随便抓"）；解析加受控超时（隐式键 `dns_timeout_secs`，默认 5s）；校验后解析出的已验 IP 经进程内 pin 代理固定连接（primp 只连代理、永不二次解析），Host 头/SNI 保持原域名，DNS rebinding 的 TOCTOU 窗口关闭；`BING_ALLOW_PRIVATE_FETCH=1` 显式豁免时退回 v1.4 直连行为。版本号同时收口（plugin.yaml 此前停在 1.3.1）。
- **v1.6**（2026-11-30 修复批次·诊断随查询）：F17 诊断改**随单次查询返回**——`ladderSearchHtml`/`searchHtmlEntry`/`runHtmlSearchBounded` 返回 `(results, debug)`，不再用模块级"最近一次"全局（并发查询会互相顶掉彼此的诊断，报错时挂的是别人的档数）。**失败输出不带查询原文与 URL**：debug 只收白名单数值键（`tiers_tried`/`final_html_bytes`），worker 失败信封与父进程异常文本经 `_scrubQuery` 抠掉查询/URL（原文+百分号编码形态）与一切 `http(s)://` token；worker 内部异常不再原样上送（防上游复述的查询经错误回灌模型上下文）。RSS 系函数（`crawlBing2RawRSS`/`parseBingRSS`/`crawlBing2RawRSSWithFingerprint`/`ladderSearch`）docstring 统一标注**已退役（保留不删）**。回归见 `tests/test_search_diagnostics.py`（假 ctx + 假信封 + 本地假服务，零真实网络），既有 `probe_v14`/`probe_v15` 同步迁到新返回形状。
- **v1.6.1**（2026-12-08 防御性修复批次）：①**抓取阶段限解压后读取字节**——search/extract 两通道改 primp `stream=True` + `iter_bytes` 边读边计数（`readResponseBounded`），超限立即 close 断连、响亮报错点名 limit（`fetch_max_bytes` 手写键，默认 8MB）；gzip 炸弹按**解压后**字节计，Content-Length 可缺可假不再信；无法安全读取的传输清楚报告，不静默截半页、不扩大网络能力。②**父进程读 worker stdout 亦有界**——`_runWorkerBounded` 不再 `communicate` 整包缓冲，改 stdin 写入 + stdout 有界续读（`worker_stdout_max_bytes` 手写键，默认 16MB），超限 terminate→kill 并报错。③**外部内容标记不可信**——search 的 title/description 与 extract 的 raw_content（隔离与进程内两条路径同口径）加 `[外部内容·不可信]` 围栏头（幂等），只动字段值不动基本结构（success/data/web、url/title/content/raw_content 键；url 保持裸值供消费端直接请求）。④**进程内与隔离错误同一脱敏**——`subprocess_isolation=false` 的 extract 错误从 `str(e)` 改为 `_scrubQuery(e, url)`，与隔离路径完全一致。回归见 `tests/test_defensive_hardening.py`（11 项，benign 本地假服务 + 假信封，零真实外网；RED 9 项在 before 快照复现）。

## 安装与启用（依赖走 Hermes PM 新格式）

1. 目录放入 `$HERMES_HOME/plugins/custom-plugins/web-bingsearch/`（可嵌一级分类目录）。
2. **依赖声明在 `pyproject.toml`**（PM 新格式：`[project].dependencies = ["primp>=2.0.1"]`，uv workspace 成员，metadata-only 不打包插件本身）。`hermes pm install` 会把 primp 装进 Hermes 环境；首次 enable 时也有依赖同意询问。**不需要手动 pip install，也不往主环境/Hermes venv 手动装东西。**
   - 本机 pypi.org 直连超时的话，给 PM 同步设镜像：`UV_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`（PM 会把 pip.conf/UV_INDEX_URL 桥接给 uv）。
3. `config.yaml` → `plugins.enabled` 加一行。三个容易混淆的名字，各司其职：
   - **目录名** `web-bingsearch`：决定 `plugins.enabled` 里的 key（嵌套放置时是 `custom-plugins/web-bingsearch`）；
   - **manifest name** `web-bing-search`：`plugin.yaml` 里的 `name:`，gate 同时接受它；
   - **provider id** `bing-search`：`__init__.py` 里 `name` property 返回的值，选后端时**只用这个**。
4. `config.yaml` → `web.search_backend: bing-search`（正文提取同理 `web.extract_backend: bing-search`）。
5. 重启 Hermes。

无需任何环境变量或 Key，`is_available()` 只检查 `primp` 可导入（不发网络请求）。

## v1.3 核心设计（2026-11-12 实测裁定，数据在 PROMPT.md）

- **客户端 primp，钉死桌面版本指纹池**（chrome_152/chrome_146/safari 轮换）。primp 2.0.1 的裸别名 `chrome`/`edge` 会随机解析到 iPhone 移动版 → Bing 返回移动页（5 条、无 h2），**禁用裸别名**。curl_cffi 本网络冷连接 19-25s 实测太慢，未纳入。
- **纯 HTML 通道，不截词**：原句完整直发，锁中文（setlang=zh-CN&ensearch=0）。RSS 蜜罐已弃。
- **多级容错解析器**：Bing 做 A/B 动态渲染，同一请求返回经典/富/移动多种 DOM。按 `b_algo` 切块，块内多级锚点（桌面 `<h2><a>` → 移动 `<a><h2>` → `a.tilk` 兜底），跨 12 个变体样本验证全过。全页 h2 不可靠（混相关搜索/图片导航）。
- **子进程隔离（根治 GIL 冻结）**：primp 可能持 GIL 卡在 native 代码，线程超时永不触发、整个 Hermes 冻死。搜索跑一次性子进程，父进程硬墙钟超时 terminate→kill（官方 ddgs 同款模板）。GIL 钩子测试证明 4s 超时击杀成立。
- **伪装层**：伪装头（MUID/随机 Accept-Language/Sec-Fetch）防御性保留——实测无质量增益，只降封禁概率。**首页预热默认关**——实测触发富页面变体（体积 3-4 倍、h2 锚点几乎全灭、结果数不增），推翻 v1.1「预热有益」。
- **蜜罐仍在**：2026-11-12 实测 HTML 通道长查询仍会返回「含查询词但全是泛泛热门页」的第二副面孔（如 fix 词典页）。垃圾检测器验货；可选截词回退（默认关，见下表）。

## Settings 开关（Settings→Plugins 面板，plugins.entries.<启用 key>.settings）

启用 key 即 `plugins.enabled` 里那一行；本插件嵌在分类目录下，实际写的是 `plugins.entries.custom-plugins/web-bingsearch.settings`（不是 manifest name `web-bing-search`）。

缺键由 register 时逐键自动补齐（走官方 writer）；你显式存的 ""/false/0 不会被覆盖。

| 开关 | 默认 | 改什么 | 实测依据 | 会引发什么 |
|---|---|---|---|---|
| `stealth_headers` | true | 发请求带 MUID/随机 Accept-Language/Sec-Fetch 全套 | A/B 实测与裸发质量相同（10/10） | 关掉画像更裸，封禁/限速概率可能上升；不提质量 |
| `warm_homepage` | **false** | 先 GET 首页收 cookie 再搜索 | 预热触发富变体：体积 190-460KB（3-4倍）、h2 锚点几乎全灭、结果数不增 | 开了纯浪费 token+解析锚点失效；仅硬封禁换画像时手动开 |
| `subprocess_isolation` | true | 搜索跑一次性子进程+硬超时击杀 | GIL 钩子测试：4s 超时、子进程确认死亡 | 关掉=进程内直跑，primp 卡死会冻死整个 Hermes（不建议） |
| `result_cache` | **false** | 同查询短 TTL 缓存 | 二次调用 0ms（缓存命中） | 开了 TTL 内拿稍旧结果；降频率墙压力 |
| `cache_ttl_secs` | 300 | 缓存有效期（秒） | — | 仅 result_cache 开时生效 |
| `search_timeout_secs` | 45 | 子进程墙钟上限（含退避重试） | 冷连接 5s+退避最坏 ~30s | 太小会误杀慢查询；超时 terminate→kill 并报错 |
| `honeypot_truncation_fallback` | **true**（v1.3.1 起） | 判垃圾时降档：截3词→最值钱单词→纯中文长句前3字 | 三轮实测：关=12/70 相关，开=53/78；蜜罐不止打长查询，3-4词也给首词homepage垃圾 | 开了长查询质量稳，代价是垃圾查询多几秒+查询语义被削；显式关=不截词原教旨，长查询可能拿泛泛结果 |
| `extract_timeout_secs` | 30 | extract 每个 URL 的墙钟上限（秒） | 子进程冷启动 ≈2.2s，30s 足够 | 手写键（未进 config_schema，面板不显示）：`plugins.entries.custom-plugins/web-bingsearch.settings.extract_timeout_secs` |
| `dns_timeout_secs` | 5 | SSRF 闸域名解析的线程超时上限（秒） | 解析挂起=整条 extract 卡死，受控超时后 fail-closed 拒绝 | v1.5 手写键（未进 config_schema）：同目录 settings 下加 `dns_timeout_secs` |
| `allow_empty` | **false** | 解析出 0 条时的语义 | v1.3 静默返回 `success:true` + 空表，模型以为"网上没有" | 手写键：默认改为 `success:false` + `error:"no results parsed"`，让上游知道是解析/封禁失败而不是真没结果；显式 true 恢复旧行为 |
| `fetch_max_bytes` | 8000000 | 抓取阶段**解压后**读取字节上限（search/extract 共用） | gzip 炸弹按解压后计；Content-Length 可缺可假 | v1.6.1 手写键（未进 config_schema）：超限 close 断连、响亮报错点名 limit，不静默截半页 |
| `worker_stdout_max_bytes` | 16000000 | 父进程读 worker stdout 的字节上限 | 被替换/失控 child 吐无限 stdout 时父进程内存不再无界 | v1.6.1 手写键：超限 terminate→kill 并报错，输出丢弃 |

## extract 说明

按 URL 抓原始 HTML 直接回 `raw_content`（伪装版：桌面指纹+伪装头+Bing Referer），不做正文解析。模型通常能自己啃 HTML，但 token 消耗比正经阅读器后端大。单个 URL 失败只标记该项 `error`，不整批失败。**返回纯列表**（包 success/data 外壳会炸掉 web_extract 消费端）。

- **每个 URL 一个一次性子进程**（受 `subprocess_isolation` 管）：primp 持 GIL 卡住时父进程能硬超时击杀，一次慢 URL 不会冻住网关。代价是每 URL 多一次 python 冷启动（≈2.2s），批量的延迟随之线性上升。
- **入口 URL 校验（SSRF 闸，v1.5 收口）**：只放行 `http/https`；scheme 检查不受环境放行变量影响；host 取 `urlsplit().hostname`，标准 IP 与 DNS 全部解析结果检查。**解析失败/超时=拒绝（fail-closed）**，不再有"判不了就放行"的口子。loopback / 私网 / link-local / 保留段 / `localhost` / 短数字 IP 一律拒绝，确实要抓内网时设 `BING_ALLOW_PRIVATE_FETCH=1`（显式豁免同时退回直连不钉定行为）。**地址钉定**：闸门解析验公开的 IP 会登记进进程内一次性 pin 代理，primp 只连该代理、永不自己二次解析——校验地址与实际连接地址同源，DNS rebinding（校验后换 IP）被挡死；Host/SNI 仍是原域名，HTTPS 证书校验不受影响。逐跳手动跟随重定向，每跳重过闸门再登记新钉。

## 合法合规提示

这是对公开搜索端点的模拟浏览器访问，请自行评估是否符合你的使用场景与 Bing 的服务条款；被限流或封 IP 属预期内风险。验证码/JS Challenge 场景本插件不过（回真浏览器，非本插件职责）。
