"""输出落盘守卫（2026-12-08 防御性修复批次）：TTS 两车道共用。

两条规则，均对齐宿主 tts_tool._resolve_output_base / _synthesize_chunks 的语义：
  1. 写盘授权：路径先过宿主同一套闸（utils.path_safety 的 ``..``/控制字符检查、
     tts_tool._MEDIA_DIRECTIVE_RE 的投递指令检查、agent.file_safety 的
     write-denied/approval 名单）。闸在发任何网络请求**之前**执行——拒绝一个
     非法输出路径不该先烧一次合成计费。宿主模块导入失败时退回同语义本地检查
     （fail-closed：判不了凭证名单就只放行普通形态路径，不发明新豁免）。
  2. 不静默覆盖：目标文件已存在（含符号链接）时绝不截断——改道同目录
     ``.<stem>.<hex><ext>`` 新文件（宿主 _synthesize_chunks 同款手法），
     返回真实写入的路径。宿主按返回值投递/清扫，改道必须如实上报，
     不许"返回原路径、实际写别处"的静默错位。
"""
from __future__ import annotations

import logging
import os
import re
import uuid
from pathlib import Path

logger = logging.getLogger("hermes.dashscope_native.output")

# 宿主 tools/tts_tool.py _MEDIA_DIRECTIVE_RE 同款（引号/锚定路径两种形态）；
# 宿主可导入时直接用宿主那份，这里只是断链兜底。
_MEDIA_DIRECTIVE_RE = re.compile(r"media:\s*[`'\"*_]*(?:[`'\"]|[a-z]:[/\\]|~?/)", re.IGNORECASE)
_UNSAFE_PATH_CHARS = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]")


def check_output_path(path: str) -> None:
    """写盘授权闸：不合法即响亮 ValueError（调用方在发网络请求前调用）。"""
    raw = str(path or "")
    if not raw.strip():
        raise ValueError("dashscope-native voice: empty output_path")
    try:
        from utils.path_safety import has_traversal_component, has_unsafe_path_chars
    except Exception:
        has_traversal_component = lambda p: ".." in Path(p).parts  # noqa: E731
        has_unsafe_path_chars = lambda p: bool(_UNSAFE_PATH_CHARS.search(p))  # noqa: E731
    if has_unsafe_path_chars(raw):
        raise ValueError(
            "dashscope-native voice: output_path contains control characters or line "
            "separators; use a plain filesystem path")
    try:
        from tools.tts_tool import _MEDIA_DIRECTIVE_RE as host_media_re
    except Exception:
        host_media_re = _MEDIA_DIRECTIVE_RE
    if host_media_re.search(raw):
        raise ValueError(
            "dashscope-native voice: output_path must not contain a media directive "
            "(MEDIA:<path>)")
    if has_traversal_component(raw):
        raise ValueError(
            "dashscope-native voice: output_path contains '..' traversal component. "
            "Use an absolute path or one relative to the current directory without '..'.")
    expanded = str(Path(raw).expanduser())
    try:
        from agent.file_safety import is_write_approval_required, is_write_denied
    except Exception:
        # 宿主闸断链：不发明豁免，也不假称查过名单——只保留上面的形态检查。
        logger.debug("dashscope-native voice: host file_safety unavailable; shape checks only")
        return
    if is_write_denied(expanded) or is_write_approval_required(expanded):
        raise ValueError(
            "dashscope-native voice: output_path targets a protected credential or "
            "system path (host write authorization). Choose a normal audio output location.")


def write_audio_no_clobber(final_path: str, audio: bytes) -> str:
    """落盘 + 不静默覆盖：已存在的目标改道旁路新文件，返回真实写入路径。

    与宿主 _synthesize_chunks 同款：``.stem.<uuid hex>.ext`` 隐藏文件落在同目录，
    原文件一个字节不动。目标不存在时写原路径（行为不变项）。
    """
    target = Path(final_path)
    if os.path.lexists(target):
        rerouted = target.with_name(f".{target.stem}.{uuid.uuid4().hex}{target.suffix}")
        logger.info("dashscope-native voice: output target exists — writing beside it "
                    "(no silent overwrite): %s", rerouted.name)
        target = rerouted
    target.write_bytes(audio)
    return str(target)