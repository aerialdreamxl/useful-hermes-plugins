"""better-pricing — 独立计费查询台 + 可选向 Hermes 计费管线回报价格。

设计契约（2026-09-21 定，示例配置 plugins/better-pricing.yaml）：
* 价目表来自 better-pricing.yaml（$HERMES_HOME/ 优先，插件目录兜底），不落任何
  衍生状态；查询时直读 state.db（mode=ro + query_only）现算。
* 注册 `hermes pricing-plus`（CLI 子命令）与 `/pricing-plus`（会话内 slash）。
* native_report: USD--本币价 ÷ multiply 换算成美元回报 Hermes；
                 raw--兼容旧配置，保留本币报表，不向美元列写入原币金额；
                 disable--不回报，只做独立查询。
* multiply: 几个该币种计 1 美金；0 = 独立体系（如魔粒），永不回报、不入美元总额。
* calculates: token（input/output/cache 每百万token价）| calls（每次调用价）| free。
* 回报走 estimate_usage_cost 包装：命中价目表 → CostResult(status=estimated,
  source=user_override)；未命中 → 原逻辑。
"""

from __future__ import annotations

import atexit
import logging
import math
import os
import sqlite3
import time
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent
_cfg_cache: Dict[str, Any] = {"path": "", "mtime": 0.0, "data": None, "issues": ()}

# ---------------------------------------------------------------------------
# 配置加载（mtime 热重载：改 yaml 即时生效）
# ---------------------------------------------------------------------------

def config_path() -> Optional[Path]:
    env = os.environ.get("BETTER_PRICING_CONFIG")
    if env and Path(env).is_file():
        return Path(env)
    candidates: List[Path] = []
    try:
        from hermes_constants import get_hermes_home
        candidates.append(get_hermes_home() / "better-pricing.yaml")
    except Exception:
        pass
    candidates.append(PLUGIN_DIR / "better-pricing.yaml")
    candidates.append(PLUGIN_DIR.parent / "better-pricing.yaml")  # 开发态布局
    # 故意不读 Path.cwd()：进程当前目录可以被任意仓库/目录劫持，价目表只认
    # $HERMES_HOME 与插件目录（找不到就当无价目，绝不拿别人的 yaml 报账）。
    for c in candidates:
        if c.is_file():
            return c
    return None


def load_config(force: bool = False) -> Optional[dict]:
    path = config_path()
    if path is None:
        return None
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if not force and _cfg_cache["data"] is not None and _cfg_cache["mtime"] == mtime \
            and _cfg_cache["path"] == str(path):
        return _cfg_cache["data"]
    try:
        try:
            import yaml
        except ModuleNotFoundError:
            # 运行时（PM 工具链）不带 PyYAML，只有 ruamel；hermes_yaml 是核心自带的
            # safe_load/safe_dump 兼容层，回退到它，行为不变。
            import hermes_yaml as yaml
        with open(path, encoding="utf-8-sig") as f:
            data = yaml.safe_load(f)
    except Exception as exc:
        logger.warning("better-pricing: config read failed %s: %s", path, exc)
        return _cfg_cache["data"] if _cfg_cache["path"] == str(path) else None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        logger.warning("better-pricing: config read failed %s: top-level YAML is not a mapping", path)
        return None
    issues = _validate_config(data)
    for msg in issues:
        logger.warning("better-pricing: 价目表结构 %s: %s", path, msg)
    _cfg_cache.update(path=str(path), mtime=mtime, data=data, issues=tuple(issues))
    return data


_VALID_CALCULATES = ("token", "calls", "free")
_TOKEN_RATE_FIELDS = ("input", "output", "cache", "cache_read", "cache_write")
_RAW_WARNING = ("native_report=raw：报表照常按本币出账，但原币金额不再回报 Hermes 的 "
                "*_cost_usd 列（需要折美元回报请选 USD）。")


def _as_mapping(v: Any) -> Mapping:
    return v if isinstance(v, Mapping) else {}


def _calculate_mode(entry: Mapping) -> str:
    raw = entry.get("calculates")
    value = raw.strip().lower() if isinstance(raw, str) else ""
    return value if value in _VALID_CALCULATES else "token"


def _report_mode(cfg: Mapping) -> str:
    """归一化的报账档位；不认识的值按文档口径回落 USD。"""
    raw = cfg.get("native_report")
    value = raw.strip().lower() if isinstance(raw, str) else ""
    return value if value in ("usd", "raw", "disable") else "usd"


def _as_rate(v: Any) -> Optional[float]:
    """有限、非负单价/汇率；接受数字字符串，不把 bool 或坏值当成 0。"""
    if isinstance(v, bool) or not isinstance(v, (int, float, str, Decimal)):
        return None
    try:
        n = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) and n >= 0 else None


def _parse_price(calc: str, price: Any) -> Optional[Dict[str, float]]:
    """校验与两路计费共用；缺字段可用缺省值，显式坏字段使整条模型价失效。"""
    if calc == "free":
        return {}
    if not isinstance(price, Mapping):
        rate = _as_rate(price) if calc == "calls" else None
        return {"call": rate} if rate is not None else None
    fields = ("call", "input") if calc == "calls" else _TOKEN_RATE_FIELDS
    rates: Dict[str, float] = {}
    for field in fields:
        if field in price:
            rate = _as_rate(price[field])
            if rate is None:
                return None
            rates[field] = rate
    return rates or None


def _validate_config(data: dict) -> List[str]:
    """逐条检查 price_list 字段结构；返回人话问题清单（空 = 结构没问题）。"""
    issues: List[str] = []
    raw_mode = data.get("native_report")
    norm_mode = raw_mode.strip().lower() if isinstance(raw_mode, str) else ""
    if norm_mode == "raw":
        issues.append(_RAW_WARNING)
    elif norm_mode not in ("usd", "disable"):
        issues.append("native_report={} 不认识（可用 USD | raw | disable），按 USD 处理".format(
            raw_mode))
    plist = data.get("price_list")
    if plist is None:
        return issues
    if not isinstance(plist, Mapping):
        return issues + ["price_list 不是 mapping，整表按无价目处理"]
    for key, entry in plist.items():
        if not isinstance(entry, Mapping):
            issues.append("条目 {} 不是 mapping（{}），跳过".format(key, type(entry).__name__))
            continue
        declared = entry.get("calculates")
        if declared is None:
            issues.append("条目 {} 未写 calculates（默认按 token）".format(key))
        elif not isinstance(declared, str) or declared.strip().lower() not in _VALID_CALCULATES:
            issues.append("条目 {} calculates={} 不认识（可用 token | calls | free），按 token 处理".format(
                key, entry.get("calculates")))
        calc = _calculate_mode(entry)
        if calc != "free":
            if entry.get("multiply") is None:
                issues.append("条目 {} 缺 multiply（不折美元、不计入等值）".format(key))
            elif _as_rate(entry.get("multiply")) is None:
                issues.append("条目 {} multiply={} 不是有限非负数（不折美元、不计入等值）".format(
                    key, entry.get("multiply")))
            if entry.get("currency") in (None, ""):
                issues.append("条目 {} 缺 currency（报表币种显示为 ?）".format(key))
        models = entry.get("models")
        if models is None:
            continue
        if not isinstance(models, Mapping):
            issues.append("条目 {} models 不是 mapping（该条目按无模型处理）".format(key))
            continue
        for m, price in models.items():
            if price is None:
                continue  # 显式空值 = 该模型无价目，是合法状态（find_entry 已按未命中处理）
            if _parse_price(calc, price) is None:
                issues.append("条目 {} 模型 {} 的 {} 单价格式或数值非法（按无价目处理）".format(key, m, calc))
    return issues



def _provider_keys(billing_provider: str) -> Tuple[str, ...]:
    """custom:xxx 与裸 xxx 互为候选，宽松匹配价目表键。"""
    bp = (billing_provider or "").strip()
    out = [bp]
    if bp.startswith("custom:"):
        out.append(bp.split(":", 1)[1])
    elif bp:
        out.append("custom:" + bp)
    return tuple(k for k in out if k)


def _list_price(entry: Mapping, model: str) -> Any:
    """在 entry["models"] 里查该模型价：先精确、再大小写不敏感；查不到返回 None。
    models 写成非 mapping（坏条目）同样返回 None，由 _validate_config 告警，绝不崩。"""
    models = _as_mapping(entry.get("models"))
    price = models.get(model)
    if price is None:
        price = {str(k).lower(): v for k, v in models.items()}.get((model or "").lower())
    return price


def find_entry(cfg: dict, billing_provider: str, model: str) -> Optional[dict]:
    """返回 {entry, key, price}；price=None 只出现在 calculates=free 的条目（free 提供商
    不要求列模型）。有价目条但没列该模型 → 视为未命中返回 None，绝不返回 price=None：
    上层会把它算成 0 元并计入“有价”，是把无价目静默核销成免费（N26）。
    绝不跨提供商借价，也绝不按模型名全表兜底（F17）：不同线路同名模型的记账口径
    （币种/汇率/单位）互不相通，借来的价错得比“无价目”更难发现。provider 键完全不
    命中 → 返回 None，上层走宿主默认口径（不把缺价当零，也不拿别家同名模型价）。"""
    plist = _as_mapping(_as_mapping(cfg).get("price_list"))
    for key in _provider_keys(billing_provider):
        entry = plist.get(key)
        if not isinstance(entry, Mapping):
            continue
        calc = _calculate_mode(entry)
        price = None if calc == "free" else _list_price(entry, model)
        if _parse_price(calc, price) is None:
            continue  # 缺价或坏价：不猜价，按未命中处理
        return {"entry": entry, "key": key, "price": price}
    # 到这里：提供商条目存在却没列这个模型，或提供商键完全不命中（F17）。两种都是
    # 无价目——绝不按模型名去全表借价，上层（报表/回报）走宿主默认口径。
    return None

# ---------------------------------------------------------------------------
# 单价计算（该提供商体系内的本币原价）
# ---------------------------------------------------------------------------

def native_cost(entry: Mapping, price: Any, counts: Dict[str, int]) -> Optional[float]:
    """token: {input,output,cache[,cache_write]} 元/百万token；
       calls: 数字 = 每次调用价；free: 0；缺价或金额溢出：None。"""
    calc = _calculate_mode(entry)
    rates = _parse_price(calc, price)
    if rates is None:
        return None
    if calc == "free":
        return 0.0
    if calc == "calls":
        amount = rates.get("call", rates.get("input", 0.0)) * int(counts.get("api_call_count", 0) or 0)
    else:
        cache_r = rates.get("cache", rates.get("cache_read", 0.0))
        cache_w = rates.get("cache_write", cache_r)
        amount = (rates.get("input", 0.0) * (int(counts.get("input_tokens", 0) or 0) / 1_000_000.0)
                  + rates.get("output", 0.0) * (int(counts.get("output_tokens", 0) or 0) / 1_000_000.0)
                  + cache_r * (int(counts.get("cache_read_tokens", 0) or 0) / 1_000_000.0)
                  + cache_w * (int(counts.get("cache_write_tokens", 0) or 0) / 1_000_000.0))
    return amount if math.isfinite(amount) else None


def _usd_equivalent(native: float, mult: Optional[float]) -> Optional[float]:
    if not mult:
        return None
    amount = native / mult
    return amount if math.isfinite(amount) else None

# ---------------------------------------------------------------------------
# 用量查询（state.db 只读）
# ---------------------------------------------------------------------------

def state_db_path() -> Optional[Path]:
    env = os.environ.get("BETTER_PRICING_STATE_DB")
    if env and Path(env).is_file():
        return Path(env)
    try:
        from hermes_constants import get_hermes_home
        p = get_hermes_home() / "state.db"
        if p.is_file():
            return p
    except Exception:
        pass
    return None


_COUNT_KEYS = ("api_call_count", "input_tokens", "output_tokens",
               "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")

_USAGE_SQL = """
SELECT smu.billing_provider, smu.model, smu.task,
       SUM(smu.api_call_count) AS api_call_count,
       SUM(smu.input_tokens) AS input_tokens,
       SUM(smu.output_tokens) AS output_tokens,
       SUM(smu.cache_read_tokens) AS cache_read_tokens,
       SUM(smu.cache_write_tokens) AS cache_write_tokens,
       SUM(smu.reasoning_tokens) AS reasoning_tokens
FROM session_model_usage smu
JOIN sessions s ON s.id = smu.session_id
WHERE (? <= 0 OR s.started_at >= ?)
GROUP BY smu.billing_provider, smu.model, smu.task
ORDER BY smu.billing_provider, smu.model
"""


def fetch_usage(days: float = 0.0) -> List[sqlite3.Row]:
    db = state_db_path()
    if db is None:
        return []
    # sqlite URI 在 Windows 下要求正斜杠（D:/x），反斜杠直接打不开
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        cutoff = (time.time() - days * 86400) if days > 0 else 0
        return conn.execute(_USAGE_SQL, (cutoff, cutoff)).fetchall()
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# 报表引擎（CLI 与 slash 共用；never raises）
# ---------------------------------------------------------------------------

def _compact(v: int) -> str:
    v = int(v or 0)
    if v >= 1_000_000:
        return "{:.1f}M".format(v / 1_000_000)
    if v >= 1_000:
        return "{:.0f}K".format(v / 1_000)
    return str(v)


def _fmt_money(amount: float) -> str:
    if amount == 0:
        return "0"
    if abs(amount) < 0.01:
        return "{:,.4f}".format(amount)
    return "{:,.2f}".format(amount)


HELP_TEXT = (
    "用法: hermes pricing-plus [--days N] [--provider KEY] [--aux] [--config-check]\n"
    "  独立计费报表：读 better-pricing.yaml 价目表 × state.db 实际用量，现算现出。\n"
    "  全程只读：不联网、不写库、不触发任何真实计费；native_report=raw 不再回报。\n"
    "  --days N        只看最近 N 天（默认全部时间）\n"
    "  --provider -p   按 billing_provider 子串过滤（如 dashscope）\n"
    "  --aux           包含辅助模型调用（压缩/vision 等）\n"
    "  --config-check  校验价目表可读并列出提供商\n"
    "会话内同名命令: /pricing-plus [相同参数]\n"
    "配置: better-pricing.yaml（$HERMES_HOME/ 或插件目录；改动即时生效，无需重启）"
)


def build_report(raw_args: str = "") -> str:
    days, show_aux, provider_filter = 0.0, False, ""
    toks = (raw_args or "").split()
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("--days", "-d") and i + 1 < len(toks):
            try:
                days = float(toks[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        if t == "--aux":
            show_aux = True
            i += 1
            continue
        if t in ("--provider", "-p") and i + 1 < len(toks):
            provider_filter = toks[i + 1]
            i += 2
            continue
        if t in ("--help", "-h"):
            return HELP_TEXT
        i += 1

    cfg = load_config()
    if cfg is None:
        return ("better-pricing: 未找到或无法解析 better-pricing.yaml"
                "（$BETTER_PRICING_CONFIG → $HERMES_HOME/ → 插件目录；顶层必须是 mapping，"
                "解析失败见日志告警）")
    rows = [r for r in fetch_usage(days)
            if show_aux or (r["task"] or "main") == "main"]
    if provider_filter:
        rows = [r for r in rows if provider_filter in (r["billing_provider"] or "")]
    if not rows:
        return "better-pricing: 窗口内没有匹配的用量记录（--days N 调窗口，--aux 含辅助调用）"

    report_mode = _report_mode(cfg)
    window = "全部时间" if days <= 0 else "最近 {} 天".format(
        int(days) if days == int(days) else days)

    # 聚合 (provider, model) → 计数
    agg: Dict[Tuple[str, str], Dict[str, int]] = {}
    for r in rows:
        a = agg.setdefault((r["billing_provider"] or "?", r["model"]),
                           {k: 0 for k in _COUNT_KEYS})
        for k in _COUNT_KEYS:
            a[k] += (r[k] or 0)

    lines: List[str] = [
        "better-pricing · 窗口 {} · 报账模式 native_report={}".format(window, report_mode),
        "  {:<26} {:<24} {:>6} {:>8} {:>8} {:>12}  {:>16}".format(
            "PROVIDER", "MODEL", "CALLS", "IN", "OUT", "CACHE-R/W", "COST"),
        "  " + "-" * 100,
    ]
    usd_equiv = 0.0            # 供参考的美元等值（mult>0 条目）
    currency_subtotals: Dict[str, float] = {}
    iso_rows: List[str] = []
    priced = unpriced = 0

    for (prov, model), a in sorted(agg.items()):
        hit = find_entry(cfg, prov, model)
        if hit is None:
            unpriced += 1
            cost_cell = "无价目"
        else:
            entry, price = hit["entry"], hit["price"]
            calc = _calculate_mode(entry)
            currency = str(entry.get("currency") or "?")
            mult = _as_rate(entry.get("multiply"))
            native = native_cost(entry, price, a)
            # 自有界面：永远按配置币种显示；USD 换算只发生在向 Hermes 报账时
            if native is None:
                # 双保险：坏价/溢出在上游已按未命中拦截，这里兜住手改 dict 的调用方。
                unpriced += 1
                cost_cell = "无价目"
            elif calc == "free":
                priced += 1
                cost_cell = "free"
            else:
                usd = _usd_equivalent(native, mult)
                priced += 1
                if usd is None:
                    iso_rows.append("{}/{} ≈ {} {}".format(
                        prov, model, _fmt_money(native), currency))
                    cost_cell = "{} {} (独立)".format(_fmt_money(native), currency)
                else:
                    currency_subtotals[currency] = currency_subtotals.get(currency, 0.0) + native
                    usd_equiv += usd
                    cost_cell = "{} {}".format(_fmt_money(native), currency)
        lines.append("  {:<26} {:<24} {:>6} {:>8} {:>8} {:>12}  {:>16}".format(
            prov[:26], model[:24], "{:,}".format(a["api_call_count"]),
            _compact(a["input_tokens"]), _compact(a["output_tokens"]),
            "{}/{}".format(_compact(a["cache_read_tokens"]), _compact(a["cache_write_tokens"])),
            cost_cell))

    lines.append("")
    for curcy, amt in sorted(currency_subtotals.items()):
        lines.append("小计 [{}]: {}".format(curcy, _fmt_money(amt)))
    if currency_subtotals:
        lines.append("美元等值（仅用于向 Hermes 报账）: USD {}".format(_fmt_money(usd_equiv)))
    for s in iso_rows:
        lines.append("独立体系不计入总额: " + s)
    if report_mode == "raw":
        lines.append("注意: " + _RAW_WARNING)
    lines.append("有价 {} · 无价目 {} · 行 {}".format(priced, unpriced, len(agg)))
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# 回报 Hermes 计费管线（estimate_usage_cost 包装；按 native_report 档位）
# ---------------------------------------------------------------------------

_INJECT_STATE: Dict[str, Any] = {
    "patched": False, "orig": None, "wrapper": None, "aggregate": None, "sites": (),
}
_ATEXIT_STATE = {"registered": False}

# 补丁落在这些模块的 from-import 绑定上（install 与 uninstall 共用同一份清单）
_REPORT_SITES = ("agent.turn_usage", "agent.insights")


def _calls_count_unknown(mode: str) -> Any:
    """calls 档位缺少可信调用数：不拿宿主默认 1 次瞎算，响亮回报 unknown。"""
    from agent.usage_pricing import CostResult
    return CostResult(
        amount_usd=None, status="unknown", source="user_override", label="n/a",
        pricing_version="better-pricing:{}".format(mode),
        notes=("better-pricing calls pricing skipped: no trustworthy request count "
               "(aggregate consumers lose request_count; default 1 would underbill)",))


def _pricing_from_config(model: str, provider: Optional[str], usage: Any,
                         *, trusted_request_count: bool = True) -> Optional[Any]:
    """命中价目表且允许回报 → CostResult；否则 None（走原逻辑）。

    trusted_request_count=False 时（insights / 通用聚合消费者），calls 档位一律按
    缺可信计数处理：CanonicalUsage.request_count 的默认 1 无法和"真有 1 次"区分。"""
    cfg = load_config()
    if cfg is None:
        return None
    mode = _report_mode(cfg)
    if mode in ("disable", "raw"):
        # disable 与 raw 都不回报：raw 曾把原币数值写进 amount_usd 列，会误导下游
        # 美元报表；保留该配置档位（报表照常按本币出账），仅停掉这条美元回报。
        return None
    hit = find_entry(cfg, provider or "", model)
    if hit is None:
        return None
    entry, price = hit["entry"], hit["price"]
    if _calculate_mode(entry) == "calls":
        rc = getattr(usage, "request_count", None)
        if isinstance(rc, bool) or not isinstance(rc, int) or rc < 1:
            return _calls_count_unknown(mode)
        if not trusted_request_count:
            return _calls_count_unknown(mode)
        # CanonicalUsage 的 request_count 默认就是 1，和"真发生了 1 次调用"不可区分；
        # 只有当对象带着任何 token 活动痕迹时，1 才是可信的单次请求。
        tokens = sum(getattr(usage, k, 0) or 0 for k in
                     ("input_tokens", "output_tokens", "cache_read_tokens",
                      "cache_write_tokens", "reasoning_tokens"))
        if rc == 1 and tokens <= 0:
            return _calls_count_unknown(mode)
    counts = {
        "api_call_count": getattr(usage, "request_count", 0),
        "input_tokens": getattr(usage, "input_tokens", 0),
        "output_tokens": getattr(usage, "output_tokens", 0),
        "cache_read_tokens": getattr(usage, "cache_read_tokens", 0),
        "cache_write_tokens": getattr(usage, "cache_write_tokens", 0),
    }
    native = native_cost(entry, price, counts)
    if native is None:
        return None
    if _calculate_mode(entry) == "free":
        amount = Decimal(str(native))
    else:
        usd = _usd_equivalent(native, _as_rate(entry.get("multiply")))
        if usd is None:
            return None  # 缺汇率 / 独立体系 / 溢出：不回报，走原逻辑
        amount = Decimal(repr(usd))
    from agent.usage_pricing import CostResult, format_cost_label
    currency = str(entry.get("currency") or "")
    mult = entry.get("multiply")
    return CostResult(
        amount_usd=amount, status="estimated", source="user_override",
        label=format_cost_label(amount),
        pricing_version="better-pricing:{}".format(currency or mode),
        notes=("better-pricing native_report={} currency={} mult={}".format(mode, currency, mult),))


def _bp_orig_of(func: Any) -> Optional[Any]:
    """wrapper 自报原函数：热重载后本模块被重新 import，靠它认领上一代 wrapper。"""
    return getattr(func, "__bp_orig__", None)


def uninstall_report_hook() -> bool:
    """把 estimate_usage_cost 及其绑定点的原函数引用放回去；幂等，可反复调用。

    真正的卸载路径是 ``ctx.on_unload(uninstall_report_hook)``（见 register）：核心的
    VALID_HOOKS 里没有卸载 hook，但 PluginContext.on_unload 是宿主管理的注册项，
    禁用插件/强制重发现时 ledger 会 dispose 它并调用本函数。
    atexit 只是进程退出兜底（也覆盖 register 之后才懒装上、却再没人卸载的场景）。"""
    wrapper, orig = _INJECT_STATE.get("wrapper"), _INJECT_STATE.get("orig")
    agg = _INJECT_STATE.get("aggregate")
    restored = 0
    if wrapper is not None and orig is not None:
        try:
            import agent.usage_pricing as up
            if getattr(up, "estimate_usage_cost", None) is wrapper:
                up.estimate_usage_cost = orig      # 还原成同一个函数对象（id 不变）
                restored += 1
        except Exception:
            pass
        for mod_name in _REPORT_SITES:
            try:
                m = __import__(mod_name, fromlist=["estimate_usage_cost"])
            except Exception:
                continue
            if getattr(m, "estimate_usage_cost", None) in (wrapper, agg):
                setattr(m, "estimate_usage_cost", orig)
                restored += 1
    _INJECT_STATE.update(patched=False, orig=None, wrapper=None, aggregate=None, sites=())
    if restored:
        logger.info("better-pricing: report hook removed (%d binding(s) restored)", restored)
    return restored > 0


def install_report_hook() -> bool:
    """patch usage_pricing.estimate_usage_cost + 顶层 from-import 绑定点。幂等（含热重载后重装）。"""
    if _INJECT_STATE["patched"]:
        return True
    try:
        import agent.usage_pricing as up
    except Exception:
        return False
    current = up.estimate_usage_cost
    # 强制重新发现插件会清 sys.modules 再 import 本模块（_clear_plugin_submodules），旧
    # wrapper 还挂在核心上：认领它记下的原函数，绝不 wrapper 套 wrapper。
    orig = _bp_orig_of(current) or current
    _INJECT_STATE["orig"] = orig

    def wrapper(model_name, usage, *, provider=None, base_url=None, api_key=None,
                _bp_trusted=True, **kw):
        # insights 等离线消费者传 usage 的形态是 token 计数 dict 而非 CanonicalUsage；
        # 这类聚合入口没有可信 request_count（宿主 CanonicalUsage 默认 1）。
        trusted = _bp_trusted
        if usage is None and isinstance(kw.get("usage"), dict):
            from agent.usage_pricing import CanonicalUsage as _CU
            trusted = False
            usage = _CU(**{k: kw["usage"].get(k, 0) or 0
                           for k in ("input_tokens", "output_tokens",
                                     "cache_read_tokens", "cache_write_tokens")})
        try:
            injected = _pricing_from_config(model_name, provider, usage,
                                            trusted_request_count=trusted)
        except Exception as exc:  # fail-open：绝不打断会话回合
            logger.debug("better-pricing inject failed: %s", exc)
            injected = None
        if injected is not None:
            return injected
        return orig(model_name, usage, provider=provider, base_url=base_url, api_key=api_key, **kw)

    setattr(wrapper, "__bp_orig__", orig)       # 供下一代模块认领 / 卸载校验
    setattr(wrapper, "__bp_owner__", "better-pricing")
    up.estimate_usage_cost = wrapper
    # insights 聚合消费没有逐请求计数，绑一个强制不信任 request_count 的代打。
    def _aggregate_wrapper(model_name, usage, *, provider=None, base_url=None, api_key=None, **kw):
        return wrapper(model_name, usage, provider=provider, base_url=base_url,
                       api_key=api_key, _bp_trusted=False, **kw)
    setattr(_aggregate_wrapper, "__bp_orig__", orig)
    setattr(_aggregate_wrapper, "__bp_owner__", "better-pricing")
    sites: List[str] = []
    for mod_name in _REPORT_SITES:
        try:
            m = __import__(mod_name, fromlist=["estimate_usage_cost"])
        except Exception:
            continue
        cur = getattr(m, "estimate_usage_cost", None)
        # 原绑定，或上一代 wrapper（热重载残留）→ 都换成这一代，避免多层包装
        if cur is orig or _bp_orig_of(cur) is not None:
            target = (_aggregate_wrapper if mod_name == "agent.insights"
                      else wrapper)
            setattr(m, "estimate_usage_cost", target)
            sites.append(mod_name)
    _INJECT_STATE.update(patched=True, wrapper=wrapper, aggregate=_aggregate_wrapper,
                         sites=tuple(sites))
    if not _ATEXIT_STATE["registered"]:
        atexit.register(uninstall_report_hook)   # 进程退出兜底还原
        _ATEXIT_STATE["registered"] = True
    logger.info("better-pricing: report hook installed (native_report=%s)",
                (load_config() or {}).get("native_report"))
    return True

# ---------------------------------------------------------------------------
# CLI / slash 注册
# ---------------------------------------------------------------------------

def _cli_setup(parser) -> None:
    parser.add_argument("--days", "-d", type=float, default=0.0, help="窗口天数（0=全部）")
    parser.add_argument("--provider", "-p", default="", help="billing_provider 子串过滤")
    parser.add_argument("--aux", action="store_true", help="包含辅助调用")
    parser.add_argument("--config-check", action="store_true", help="校验价目表可读")


def _cli_handler(args) -> int:
    if getattr(args, "config_check", False):
        cfg = load_config(force=True)
        path = config_path()
        if cfg is None:
            print("better-pricing: 未找到配置文件")
            return 1
        plist = cfg.get("price_list") or {}
        plist = _as_mapping(plist)
        print("配置 OK: {}".format(path))
        issues = _cfg_cache.get("issues") or _validate_config(cfg)
        for msg in issues:
            print("  [告警] {}".format(msg))
        print("native_report={} · 提供商 {} 个:".format(cfg.get("native_report"), len(plist)))
        for key, entry in plist.items():
            if isinstance(entry, Mapping):
                print("  {}: calculates={} currency={} multiply={} models={}".format(
                    key, entry.get("calculates"), entry.get("currency"),
                    entry.get("multiply"), len(_as_mapping(entry.get("models")))))
        return 0
    extra: List[str] = []
    if getattr(args, "days", 0):
        extra += ["--days", str(args.days)]
    if getattr(args, "provider", ""):
        extra += ["--provider", args.provider]
    if getattr(args, "aux", False):
        extra.append("--aux")
    print(build_report(" ".join(extra)))
    return 0


def _slash_handler(raw_args: str = "", **kwargs):
    return build_report(raw_args)


def register(ctx) -> None:
    ctx.register_cli_command(
        name="pricing-plus", help="独立计费报表（better-pricing.yaml × state.db 现算）",
        setup_fn=_cli_setup, handler_fn=_cli_handler,
        description="Read-only cost desk: renders per-provider/model token & call spend from "
                    "your own price list; optional report-back into Hermes billing.")
    ctx.register_command(
        name="pricing-plus", handler=_slash_handler,
        args_hint="[--days N] [--provider KEY] [--aux]",
        description="独立计费报表（同 `hermes pricing-plus`）")
    # 卸载路径：禁用插件 / 强制重发现时 ledger 会 dispose 这条注册 → 还原 estimate_usage_cost。
    # （VALID_HOOKS 里没有卸载 hook 名，PluginContext.on_unload 才是真接口。）
    try:
        ctx.on_unload(uninstall_report_hook)
    except Exception:
        pass
    ok = install_report_hook()
    if not ok:
        try:
            ctx.register_hook("pre_llm_call", _lazy_install_hook)
        except Exception:
            pass


def _lazy_install_hook(**kwargs):
    if not _INJECT_STATE["patched"]:
        install_report_hook()
    return None
