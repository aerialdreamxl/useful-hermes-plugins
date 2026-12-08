# better-pricing — 自定义模型报价表 / 独立计费台

Hermes 内置计费只认 OpenRouter、内置快照表和端点自报价格三套来源——如果你用的是**阿里云百炼、Token Plan、或任何自定义 OpenAI 兼容端点**，`hermes insights` 和桌面端的费用列会全部显示 `$0.00 / unknown`。本插件让你**手工誊一份价目表**，即按此价格实时算账。

> 设计契约：独立旁路工具，**不改写** Hermes 的 `usage_pricing.py` 源码——只在内存里包装 `estimate_usage_cost`（可通过插件卸载恢复，见「已知边界」）；对 `state.db` 只读，不落任何衍生状态；改配置文件即时生效（mtime 热载），无需重启。

## 快速开始

1. 把本目录放进 `$HERMES_HOME/plugins/`（与其它插件平级，或套一层分类目录如 `plugins/custom-plugins/better-pricing/`，Hermes 支持一级递归）。
2. `config.yaml` → `plugins.enabled` 加一行 `better-pricing`（嵌套放置时写 `custom-plugins/better-pricing`）。
3. 写价目表 `$HERMES_HOME/better-pricing.yaml`（见下节）。
4. 重启 Hermes（钩子随插件在进程启动时装载）。

## 价目表格式（`better-pricing.yaml`）

```yaml
native_report: USD        # 向 Hermes 报账的方式：USD | raw | disable（raw 保留兼容，不再回报美元列）
price_list:
  custom:dashscope-token-plan:     # key = state.db 里的 billing_provider 原文
    calculates: token              # token | calls | free
    currency: CNY
    multiply: 7.2                  # 1 USD = 7.2 CNY；0 = 独立体系（永不折成美元）
    models:
      # 单位：元 / 百万 tokens，直接照抄百炼价格表即可
      qwen3.8-flash: { input: 1.2, output: 7.2, cache: 0.24 }
      qwen3.8-max:   { input: 12, output: 36, cache: 1.5 }
  custom:credits-provider:         # 例：按次计费的"XX粒"体系
    calculates: calls
    currency: 魔粒
    multiply: 0
    models:
      model-1: 1                   # 每次 API 调用 1 粒
  custom:free-tier:
    calculates: free               # 免费额度通道，记账为 0
```

字段语义：

| 字段 | 说明 |
|---|---|
| `native_report` | `USD`：按 `multiply` 折算成美元写进 Hermes 费用列（桌面端 `$` 符号正确）；`raw`：档位保留兼容，报表照常按本币出账，但**不再回报** Hermes 的 `*_cost_usd` 列（旧版把原币数值写进美元列属单位误导，2026-11-30 起停回报并在 `--config-check`/报表里告警；需要折美元回报请改 `USD`）；`disable`：完全不向 Hermes 报账，只用本插件自己的报表 |
- **calls 档位的可信计数门槛**（2026-12-08 修复）：宿主 `CanonicalUsage.request_count`
  默认值为 1，"聚合消费丢了计数"和"真发生了 1 次调用"在对象上不可区分。旧版直接拿
  默认 1 计价，会让 `hermes insights` 一类离线聚合入口把整段用量按 1 次调用报账（低估）。
  现改为：只有来源可信（回合管线 `agent.turn_usage` 直通、或 request_count≥1 且伴随任何
  token 活动痕迹）才按 calls 计价；否则回报 `unknown` 并在 notes 说明原因，报表本身
  （`/pricing-plus` 读 state.db 的 api_call_count）不受影响。旧口径 → 新口径：
  离线聚合里无计数痕迹的 calls 模型从「按 1 次瞎算」变为「无价目/unknown 列示」。
| `calculates` | `token` 按 token 计费 / `calls` 按 API 调用次数 / `free` 恒为 0。价目数值允许写成字符串（`"1.25"` 与 `1.25` 同价，报表与回报同口径）；`calls` 也接受 `{ call: 价 }` / `{ input: 价 }` 写法 |
| `multiply` | 该币种对美元汇率（仅 `USD` 档回报生效）。必须是有限非负数；`0` 表示独立体系（积分/魔粒类），**从美元合计与回报中排除**，避免汇率瞎猜 |
| provider key | 与 `state.db` 的 `billing_provider` 完全一致（`hermes pricing-plus` 报表第一列就是它，照抄即可）。匹配只按 提供商键 → 该条目模型价 精确走（`custom:标签` 与裸标签互为候选），**不再按模型名全局兜底** |
| 缺模型的语义 | **提供商条目存在、但 `models:` 里没有这个模型 → 计为「无价目」，不按 0 元记账，也不借别家同名模型的价**。提供商键完全对不上同样按「无价目」处理（2026-11-29 修复：此前会借全表唯一同名模型的价，不同线路同名模型的币种/汇率口径互不相通，串账比缺价更难发现；缺价一律回落宿主默认计费口径） |
| 坏价形状的语义 | **写歪的价 = 无价目，不是 0 元也不"按 0 计"**（2026-11-30 修复）：`bool`（`True` 曾被当 1、`False` 曾被当 0）、负数、`nan`/`inf`/`"Infinity"`、token 价写成非 mapping、mapping 里显式写坏的字段（如 `output: "nan"`）一律让该模型价失效按「无价目」处理并告警；只缺字段（如只写 `input`）仍按 0 缺省。`price_list`/`models` 非 mapping 不崩，整表/该条目按无价目处理。报表与回报钩子共用同一套价目校验 |

token 计费公式：`(input×输入 + output×输出 + cache×缓存读 + cache_write×缓存写) ÷ 100万`，缓存写单价缺省沿用 `cache`。

## 使用

```
hermes pricing-plus [--days 7] [--provider dashscope] [--aux] [--config-check]
```

- 报表**永远按你配置的币种显示**（CNY 显示 CNY、魔粒显示魔粒，分币种小计），折美元仅用于报账口径。
- `--days` 窗口天数（0=全部历史；**按会话开始时间 `sessions.started_at` 筛选**，窗口内开始的会话其全部用量都计入，不是按每条用量记录的时间），`--provider` 按 billing_provider 子串过滤，`--aux` 包含辅助调用（压缩/摘要等），`--config-check` 校验价目表可读（含条目字段完整性告警，坏条目只告警不崩）。
- 会话内也可以用斜杠命令 `/pricing-plus`，参数同上。

## 与 `hermes insights` 的关系

插件的回报钩子会在**每个回合结束时**把 `estimated_cost_usd / cost_status / cost_source` 写进 `state.db`，此后 `hermes insights`、桌面端会话列表的费用列都能正常显示（它们读库，不需要插件在场）。注意两点：

- 装完插件必须**重启 Hermes 后端进程**，且只对**新会话**生效；
- 历史会话不会自动补账（行已定型为 unknown），需要的话请自行按价目表回填。

## 已知边界

- 本插件全程只读：不联网、不写库、不触发任何真实计费；报表和回报钩子都只在插件自己的进程内算数。
- 桌面端费用列硬编码 `$` 符号（前端 TSX，Python 插件改不动）；`raw` 档位为兼容保留但已停止回报，避免原币数值冒充美元。
- 汇率 `multiply` 是手工静态值，请定期自己更新。
- 按次计费（`calls`）以 `session_model_usage.api_call_count` 为准。
- **「无价目」不是 0 元**：价目表缺条目时报表给 `无价目` 并按缺口计数，不计入「有价」——这是刻意的，静默按 0 计会把真实开销藏起来。补齐 `better-pricing.yaml` 对应模型条目即可恢复有价（本机首轮实测：66 行里 7 行原本被按 0 元记账，修后显式列为缺价）。
- 配置查找顺序：`$BETTER_PRICING_CONFIG` → `$HERMES_HOME/better-pricing.yaml` → 插件目录 → 插件父目录（开发态）。**刻意不读当前工作目录**——`Path.cwd()` 兜底等于谁在哪个目录起进程谁就能塞一份价目表。
- 报账钩子是全局 monkey-patch，但可卸载：注册时挂了 `ctx.on_unload(uninstall_report_hook)`，进程退出另有 `atexit` 兜底，禁用/重载插件会把 `estimate_usage_cost` 换回原函数（幂等，热重载不会套娃）。

## 回归测试

在 Hermes 实际运行的 Python 环境执行 `python -B -m unittest discover -s tests -v`（报表/回报同口径、字符串价、坏价形状、raw 停回报等 9 条；全部走临时假价目表 + 假 state.db，不联网、不碰真实库），另跑 `python -B tests/probe_n26_f16.py`（N26/F16/F17 历史回归探针，退出码 0 = 全过）。
