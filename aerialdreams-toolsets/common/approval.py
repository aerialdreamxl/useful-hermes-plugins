"""Host human-approval seam for aerialdreams account/device writes.

2026-11-30 修复批次（写操作授权）：模型自设的 ``confirm`` 参数不是人类确认。
每个账号写/设备写执行前把**最终目标参数**（realpath 后的 argv / 端点+表单）交给
宿主真实人审面（桌面/TUI 审批面板、gateway 审批卡、CLI 人审），批准一次只放行
这一次操作：

* 走 ``request_elicitation_consent`` 且不传 ``remember_key``——once/session/always
  持久化与 allowlist 缓存都不适用；
* yolo / ``approvals.mode: off`` 是宿主对可恢复审批层的旁路旗标，旁路态下不存在
  逐次人审，本门直接拒绝（宿主无合适接口或非交互 = 拒绝）；
* 审批单文本若会被宿主展示层打码改写（redact 前后不一致），拒绝执行而不是批准
  一个与可见目标不同的操作；
* 老宿主/隔离插件主机没有该接缝时同样拒绝，绝不回退 confirm 或聊天文字承诺。

合法常规读取（匿名 B 站、ffmpeg、剪贴板读取、devices 列表等）不经过本门。
"""

from __future__ import annotations

import json
import sys


class WriteNotApproved(PermissionError):
    """没有获得本次操作的人工批准；写未执行。"""


def _human_present(approval_context) -> bool:
    if approval_context._no_user_can_answer():
        return False
    if approval_context._is_gateway_approval_context():
        # 平台会话：只有挂着可回复的通知回调（/approve 能落回这里）才算有人。
        from tools.approval import _gateway_notify_cb
        return _gateway_notify_cb(approval_context.get_current_session_key()) is not None
    if approval_context._resolve_cli_approval_callback() is not None:
        return True
    # 交互 CLI/TUI 且 stdin 真的是终端，才可能弹出 input() 审批面板。
    return bool(approval_context._is_interactive_cli() and sys.stdin.isatty())


def require_write_approval(action: str, **target) -> None:
    details = json.dumps({"action": action, **target}, ensure_ascii=True)
    if len(details) > 1500:
        raise WriteNotApproved("写操作目标参数过长，无法完整展示给人审，拒绝执行。")
    try:
        from agent.redact import redact_approval_display
        from tools import approval_context
        from tools.approval_prompt import request_elicitation_consent

        # yolo / approvals.mode off：旁路态没有逐次人审可谈——拒绝，不借道放行。
        bypass = approval_context._get_approval_mode() == "off"
        try:
            from tools.approval import _yolo_active
            bypass = bypass or _yolo_active()
        except Exception:
            pass
        if bypass:
            raise WriteNotApproved(
                "宿主审批处于 yolo / approvals.mode: off 旁路；本插件的账号/设备写"
                "要求逐次人工批准，旁路模式下拒绝执行。")
        # JSON 已把换行/控制字符转义；若展示层仍要改写这段文本，说明人看到的
        # 和将要执行的不是同一目标——拒绝而不是批准一个变形体。
        if redact_approval_display(details, force=True) != details:
            raise WriteNotApproved("写操作参数含会被打码的内容，人审单无法原样展示，拒绝执行。")
        if _human_present(approval_context):
            decision = request_elicitation_consent(
                details,
                "仅批准这一次账号/设备写操作；请核对完整目标与最终参数。",
                surface="aerialdreams-write",
                title="批准这一次写操作？")
            if decision == "accept":
                return
    except WriteNotApproved:
        raise
    except Exception:
        # 老宿主 / 隔离插件主机没有审批接缝、或投递失败：缺接口=拒绝，
        # 绝不回退到模型自设参数或聊天里的"用户说过同意"。
        pass
    raise WriteNotApproved(
        "未获得宿主对这一次写操作最终参数的人工批准（非交互、被拒、旁路或宿主无"
        "人审接口），未执行。")
