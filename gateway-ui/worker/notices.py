# -*- coding: utf-8 -*-
"""gateway-ui worker notice 跟踪器（事件反应，纯逻辑无 Qt/无 IO）。

state.json 的 notice 字段（宿主 statemachine 派生，{seq,kind,ts,platform}）
→ NoticeTracker.feed(state_dict) 判"新 notice"：
- seq 去重：同 seq 只反应一次（state 每拍重写，notice 常驻不变）；
- 启动首轮不回放：第一次 feed 只记基线 seq，陈旧 notice 不触发反应
  （worker 重启/重连不补闪上一轮的旧事件）；
- 过期忽略：notice.ts 距今 > max_age_s 视为陈旧（宿主时钟漂移/旧文件兜底）；
- seq 回退（宿主重启 seq 归零）：接受新基线但不回放，之后的增量照常。

reaction 映射 = PetWindow.play_reaction 的 kind 约定（另一并行任务实现该方法）：
done→"done" / failed→"failed" / await_input→"await_input" / stopped→"stopped"。
本模块不碰 pet_window.py / main.py——最终 tick 接线由收口接线。
"""
from __future__ import annotations

import math
import time

# notice kind → play_reaction kind（白名单；未知 kind 不反应，绝不抛）
REACTION_KINDS = {"done": "done", "failed": "failed",
                  "await_input": "await_input", "stopped": "stopped"}
NOTICE_KEEP = 16  # 与宿主快照上限一致
DEFAULT_MAX_AGE_S = 120.0   # notice 新鲜度窗：超过即陈旧（worker 停摆后恢复不补闪）


class NoticeTracker:
    """feed(state_dict) → 新 notice dict（仅 seq/kind/ts/platform）或 None。
    now_fn 可注入（单测用假时钟）；缺省 time.time。"""

    def __init__(self, max_age_s: float = DEFAULT_MAX_AGE_S, now_fn=None):
        self.max_age_s = float(max_age_s)
        self._now = now_fn or time.time
        self._epoch = None
        self._last_seq = None    # None=尚未见过任何 state（首轮基线未建立）
        self.last_notice = None  # 最近一次判定为"新"的 notice（留证/调试）

    def feed(self, state, *, ready=True, discard=False) -> dict | None:
        if not isinstance(state, dict):
            return None
        epoch, high, rows = (state.get(k) for k in ("notice_epoch", "notice_seq", "notices"))
        if isinstance(epoch, str) and epoch and type(high) is int and high >= 0 and isinstance(rows, list):
            if self._last_seq is None:
                self._epoch, self._last_seq = epoch, high
                return None  # worker 首拍建立基线（含空队列）
            if self._epoch != epoch:
                # 仍存活的 worker 看到新宿主，按新代际顺序反应，不与旧序号串线。
                self._epoch, self._last_seq = epoch, 0
            if discard:
                self._last_seq = max(self._last_seq, high)
                return None
            if not ready:
                return None
            valid = (row for row in rows[-NOTICE_KEEP:]
                     if isinstance(row, dict) and type(row.get("seq")) is int)
            for notice in sorted(valid, key=lambda row: row["seq"]):
                seq = notice["seq"]
                if not self._last_seq < seq <= high:
                    continue
                self._last_seq = seq
                out = self._reaction(notice, seq)
                if out is not None:
                    return out
            return None
        if self._epoch is not None:
            self._epoch, self._last_seq = None, None
        notice = state.get("notice")
        if not isinstance(notice, dict):
            return None          # 无 notice（null/缺字段）：不动基线
        try:
            seq = int(notice.get("seq"))
        except (TypeError, ValueError):
            return None
        if seq <= 0:
            return None
        if self._last_seq is None:
            # 启动首轮：只记基线，绝不回放陈旧 notice
            self._last_seq = seq
            return None
        if seq == self._last_seq:
            return None          # 同 seq 去重（state 每拍重写，notice 常驻）
        if seq < self._last_seq:
            # seq 回退 = 宿主重启（notice_seq 归零重数）：重设基线，不回放旧 notice，
            # 之后的增量照常反应（否则要等 seq 爬回旧基线才恢复，会漏掉重启后所有事件）。
            self._last_seq = seq
            return None
        self._last_seq = seq
        return None if discard else self._reaction(notice, seq)

    def _reaction(self, notice, seq):
        kind = REACTION_KINDS.get(str(notice.get("kind") or ""))
        if kind is None:
            return None          # 未知 kind：推进基线但不反应
        try:
            ts = float(notice.get("ts"))
        except (TypeError, ValueError):
            return None
        if not math.isfinite(ts) or abs(self._now() - ts) > self.max_age_s:
            return None          # 过期忽略
        out = {"seq": seq, "kind": kind, "ts": ts,
               "platform": str(notice.get("platform") or "")}
        self.last_notice = out
        return out

    def reaction_kind(self, notice: dict) -> str | None:
        """feed 返回值 → play_reaction kind（便捷纯函数；非法返回 None）。"""
        if not isinstance(notice, dict):
            return None
        return REACTION_KINDS.get(str(notice.get("kind") or ""))