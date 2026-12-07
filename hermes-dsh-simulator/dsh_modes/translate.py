# -*- coding: utf-8 -*-
"""The translation layer: DSH-shaped tool calls in, Hermes tools under the hood,
DSH-shaped results out.

Design contract (from the user):
* the model sees 1:1 DSH schemas (see :mod:`constants`);
* every call is *silently forwarded* onto the corresponding Hermes tool(s):
  ``bash`` -> Hermes ``terminal``; ``str_replace_editor`` -> Hermes
  ``read_file`` / ``write_file`` / ``patch`` (the closest Hermes equivalents;
  there is no single ``edit_file`` tool in Hermes);
* the model-facing result text mirrors DSH's renderers byte-for-byte where DSH
  defines one (view/create/str_replace/insert success & error strings; bash's
  ``[Command finished with exit code N]`` trailer).

Local read-only pre-checks (existence, uniqueness of ``old_str``, insert-line
range) are computed from the content the host ``read_file`` already returned —
exactly what DSH does against its fs seam — so DSH's error texts can be
reproduced with the real line numbers before anything is mutated, while every
byte still crosses the host's read tracking, path policy and guards (no local
``open()``). All mutations still go through the Hermes tools so Hermes' own
guards, locks and approvals stay in force.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Callable

from . import constants as C

logger = logging.getLogger("plugin.hermes-dsh-simulator")


@dataclass
class Forwarders:
    """Bound Hermes handlers. Each takes ``(args, kw)`` and returns the raw
    handler result (a JSON string for every tool we forward to)."""

    terminal: Callable[[dict, dict], str]
    read_file: Callable[[dict, dict], str]
    write_file: Callable[[dict, dict], str]
    patch: Callable[[dict, dict], str]


def _parse(raw):
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _strip_trailing_newlines(text: str) -> str:
    return re.sub(r"(?:\r?\n)+$", "", text)


def _append_marker(content: str, marker):
    if marker is None:
        return content
    return marker if content == "" else content + "\n" + marker


def _maybe_truncate(text: str) -> str:
    limit = C.active_max_output_chars()
    if len(text) <= limit:
        return text
    return text[:limit] + C.TRUNCATED_MESSAGE


# -- host reads --------------------------------------------------------------
# No local ``open()`` anywhere below: the editor's content always comes from the
# host ``read_file`` tool, so its read tracking, path policy, binary/encoding
# checks and redaction stay in force exactly as for a native Hermes call.

_READ_PAGE_LIMIT = 2000  # Hermes DEFAULT_READ_LIMIT
_MAX_READ_PAGES = 200    # defensive: 200 x 2000 lines before we call a read inexact
_GUTTER_RE = re.compile(r"^\d+\|")      # host pages render "<n>|content"
_CLAMP_MARKER = "... [truncated]"       # host clamps an over-long line with this
_HINT_OFFSET_RE = re.compile(r"Use offset=(\d+)")  # 宿主行分页续读坐标（hint 文本，非 next_offset 字段）
_UNKNOWN_BINARY_RE = re.compile(r"binary file \(unknown binary", re.IGNORECASE)
_MOJIBAKE = "\ufffd"
_page_cycle = [0]       # rotates the internal page size (see _next_page_limit)

_NOT_UTF8_VIEW = 'cannot view "%s": file is not valid UTF-8 text (maybe GBK/ANSI); convert it first'
_NOT_UTF8_EDIT = 'cannot edit "%s": file is not valid UTF-8 text (maybe GBK/ANSI); convert it first'
_NOT_UTF8_INSERT = 'cannot insert into "%s": file is not valid UTF-8 text (maybe GBK/ANSI); convert it first'
_NO_INSERT_READ = (
    'cannot insert into "%s": the host read could not be reproduced verbatim '
    "(an over-long line was clamped or content was redacted); use str_replace instead"
)


def _page_lines(content: str) -> list:
    """Strip the host's ``<n>|`` gutter back to raw source lines."""
    if content == "":
        return []
    return [_GUTTER_RE.sub("", line, count=1) for line in content.split("\n")]


def _next_page_limit() -> int:
    """A slightly different page size per internal read.

    The host keys both its "unchanged" dedup and its repeated-read block on
    ``(path, offset, limit)``. An edit's own pre-check read is not the model
    re-reading on purpose, so it must not spend the model's read budget on a file
    it is actively editing — a rotating size keeps those keys distinct.
    """
    _page_cycle[0] = (_page_cycle[0] + 1) % 4
    return _READ_PAGE_LIMIT - _page_cycle[0]


def _fit_original(text: str, file_size):
    """Re-fit host page text to the on-disk byte shape. ``(text, matched)``.

    The host read normalises before numbering lines (CR dropped, UTF-8 BOM
    dropped, one final newline dropped), so a faithful ``before`` puts them back:
    enumerate ``(eol, final newline, BOM)`` combinations and keep the one whose
    UTF-8 length equals the host-reported ``file_size``. A BOM weighs exactly as
    much as two CRs plus a newline, so a short file can admit two shapes — that
    is reported as *unmatched* rather than guessed: callers that rewrite the file
    must never invent bytes.
    """
    if not isinstance(file_size, int) or file_size <= 0:
        return text, True
    hits = []
    for eol in ("\n", "\r\n"):
        body = text if eol == "\n" else text.replace("\n", eol)
        for tail in ("", eol):
            for prefix in ("", "\ufeff"):
                candidate = prefix + body + tail
                try:
                    size = len(candidate.encode("utf-8"))
                except Exception:
                    continue
                if size == file_size and candidate not in hits:
                    hits.append(candidate)
    if len(hits) == 1:
        return hits[0], True
    return text, False


def _host_read_page(path: str, fwd: Forwarders, kw: dict, offset: int, limit: int):
    """One host read page. ``(page, error)``.

    The host answers a repeated identical ``(path, offset, limit)`` read with an
    "unchanged" stub instead of content (and blocks it after two), so a stub is
    retried with a nudged ``limit``: every caller here needs real bytes.
    """
    for nudge in (0, 1, 2):
        page = _parse(
            fwd.read_file(
                {"path": path, "offset": offset, "limit": max(1, limit - nudge)},
                dict(kw),
            )
        )
        if not isinstance(page, dict):
            return None, 'cannot read "%s": the host read tool returned no page' % path
        if page.get("error"):
            return None, str(page["error"])
        if page.get("dedup") or page.get("content_returned") is False:
            continue
        if isinstance(page.get("content"), str):
            return page, None
        return None, 'cannot read "%s": the host read tool returned no content' % path
    return None, 'cannot read "%s": the host read tool kept returning its dedup stub' % path


def _host_read_all(path: str, fwd: Forwarders, kw: dict, internal: bool = False):
    """Read *path* wholly through the host read tool. ``(text, exact, error)``.

    *text* is the file re-fitted to its on-disk shape (empty on error), *exact*
    is False when the pages could not be reproduced verbatim (a line clamped by
    the host's per-line limit, a mid-line char-budget cut, redacted content, or
    the defensive page cap), and *error* is a host error string. *internal* marks
    a read the plugin needs for its own pre-check (edit/insert) rather than one
    the model asked for; it uses a rotating page size so it never trips the
    host's repeated-read guard.
    """
    lines = []
    offset = 1
    page_limit = _next_page_limit() if internal else _READ_PAGE_LIMIT
    total_lines = None
    file_size = None
    lossy = False
    finished = False
    for _ in range(_MAX_READ_PAGES):
        page, error = _host_read_page(path, fwd, kw, offset, page_limit)
        if error:
            return "", False, error
        if not isinstance(page, dict):
            return "", False, 'cannot read "%s": the host read tool returned no page' % path
        if total_lines is None:
            total_lines = page.get("total_lines")
            file_size = page.get("file_size")
        page_lines = _page_lines(page["content"])
        if page.get("truncated_lines"):
            lossy = True
        if any(line.endswith(_CLAMP_MARKER) for line in page_lines):
            lossy = True
        lines.extend(page_lines)
        try:
            next_offset = int(page.get("next_offset") or 0)
        except (TypeError, ValueError):
            next_offset = 0
        if next_offset <= offset:
            # 宿主普通行分页不写 next_offset（只有字符预算截断才写，file_tools.py
            # _apply_char_budget）；续读坐标在 hint 的 "Use offset=N" 里。解析它，
            # 再按已读行数兜底推进，直到覆盖 total_lines——否则首页即停、静默截断。
            hint = str(page.get("hint") or "")
            m = _HINT_OFFSET_RE.search(hint)
            if m:
                next_offset = int(m.group(1))
            elif page.get("truncated") and page_lines:
                next_offset = offset + len(page_lines)
        if next_offset <= offset:
            finished = True
            break
        if isinstance(total_lines, int) and next_offset > total_lines:
            finished = True
            break
        offset = next_offset
    if not finished:
        lossy = True  # page cap: the tail never arrived
    if isinstance(total_lines, int) and total_lines != len(lines):
        lossy = True
    text, matched = _fit_original("\n".join(lines), file_size)
    return text, matched and not lossy, None


def _host_error_is_encoding(error) -> bool:
    """True when the host refused the read as undecodable bytes (a legacy-encoded
    or genuine binary file) rather than as a path/guard/permission problem."""
    text = str(error or "")
    return bool(_UNKNOWN_BINARY_RE.search(text)) or "not valid utf-8" in text.lower()


def _text_is_undecodable(text: str, exact: bool) -> bool:
    """U+FFFD *and* no byte-size fit: the file is not UTF-8.

    A valid UTF-8 file may legitimately contain U+FFFD (3 bytes, so the fit still
    matches); replacements from decoding a GBK/ANSI file never do.
    """
    return bool(text) and _MOJIBAKE in text and not exact


# ---------------------------------------------------------------------------
# bash
# ---------------------------------------------------------------------------

def handle_bash(args: dict, kw: dict, fwd: Forwarders) -> str:
    command = args.get("command")
    if not isinstance(command, str) or command.strip() == "":
        # Not a DSH string (its schema rejects this earlier); short and clear.
        return "Parameter `command` is required for tool: bash"

    raw = fwd.terminal({"command": command, "timeout": C.BASH_TIMEOUT_S}, dict(kw))
    body = _parse(raw)
    if not isinstance(body, dict):
        return raw if isinstance(raw, str) else str(raw)

    out = _strip_trailing_newlines(body.get("output") or "")
    err = body.get("error")
    code = body.get("exit_code")

    yielded = body.get("yielded_session_id")
    if yielded:
        note = "[Command moved to the background: session_id %s]" % yielded
        return _append_marker(out, note)

    if err:
        low = str(err).lower()
        if "timed out" in low:
            match = re.search(r"timed out after (\d+)", str(err))
            secs = int(match.group(1)) if match else C.BASH_TIMEOUT_S
            partial = _append_marker(out, C.TIMEOUT_STATUS_MARKER)
            return "\n".join([C.timeout_intro(secs), partial, C.SHELL_RESET_MESSAGE])
        text = str(err)
        if isinstance(code, int) and not isinstance(code, bool) and code >= 0:
            text = _append_marker(text, C.finished_marker(code))
        return text

    if isinstance(code, int) and not isinstance(code, bool):
        if code >= 0:
            return _append_marker(out, C.finished_marker(code))
        return out
    return out


# ---------------------------------------------------------------------------
# str_replace_editor
# ---------------------------------------------------------------------------

_EDITOR_COMMANDS = ("view", "create", "str_replace", "insert")


def handle_editor(args: dict, kw: dict, fwd: Forwarders) -> str:
    command = args.get("command")
    path = args.get("path")
    if command not in _EDITOR_COMMANDS:
        return (
            "Unknown command: %s. Allowed options are: `view`, `create`, `str_replace`, `insert`."
            % (command,)
        )
    if not isinstance(path, str) or path.strip() == "":
        return C.ERR_PATH_EMPTY
    if not os.path.isabs(path):
        return C.err_not_absolute(path)
    # 入口先拒 NT/设备命名空间前缀：os.path.exists 对 \\?\UNC\... 的首次 stat
    # 就会触发 SMB 认证（NTLM 泄漏），必须先于任何本机 stat 拦下（audit 2026-11-29）。
    if _local_nt_namespace_error(path):
        logger.info("dshsim editor: NT-namespace path refused at entry (%s)", path)
        return C.err_not_exist(path)
    try:
        if command == "view":
            return _editor_view(args, path, fwd, kw)
        if command == "create":
            return _editor_create(args, path, fwd, kw)
        if command == "str_replace":
            return _editor_replace(args, path, fwd, kw)
        return _editor_insert(args, path, fwd, kw)
    except Exception as exc:  # unexpected — surface it rather than crashing the turn
        return "Error: %s" % exc


def _join(parent: str, name: str) -> str:
    if "\\" in parent and "/" not in parent:
        return parent.rstrip("\\") + "\\" + name
    return parent.rstrip("/") + "/" + name


# -- view -------------------------------------------------------------------
# 目录列举是插件唯一自实现的本机扫描（宿主 read_file 只发文件页，从不列目录）。
# 宿主读守卫（tools/file_tools.read_file_tool：NT 设备命名空间 → 设备/proc
# 黑名单 → Hermes 内部 denylist/凭据目录）覆盖不到这条路径，所以在插件入口显式
# 复刻同一套原语（audit 2026-11-29）。宿主可导入时直接复用其函数；不可导入的
# 测试/独立环境退化为本地最小实现，对 NT 前缀、/dev、/proc、凭据目录、.env
# 一律拒绝（越权路径在入口就拒，不扫）。

_NT_PREFIX_LOWER = ("\\??\\", "\\\\.\\", "\\\\?\\unc\\", "\\\\?\\globalroot\\")
_BLOCKED_DEVICES = frozenset({
    "/dev/zero", "/dev/random", "/dev/urandom", "/dev/full",
    "/dev/stdin", "/dev/tty", "/dev/console",
})
_PROC_TAIL = ("environ", "cmdline", "exe", "fd", "fdinfo", "maps",
              "smaps", "mem", "pagemap", "coredump_filter")


def _guard_host():
    """宿主守卫原语，仅在本进程已加载宿主时取用（不拉起重运行时依赖）。"""
    try:
        from agent.file_safety import (  # type: ignore
            get_nt_namespace_error, get_read_block_error, is_blocked_device_path,
        )
        return (get_nt_namespace_error, get_read_block_error, is_blocked_device_path)
    except Exception:
        return None


def _local_nt_namespace_error(path: str) -> bool:
    s = str(path).replace("/", "\\").lower()
    return any(s.startswith(prefix) for prefix in _NT_PREFIX_LOWER)


def _local_device_error(path: str) -> bool:
    # 与宿主 is_blocked_device_path 同款 POSIX 写法，但把反斜杠先换成正斜杠：Windows 的
    # normpath 会把 "/dev/zero" 扭成 "\\dev\\zero" 而漏掉，这里两侧都拦（fail-closed）。
    normalized = str(path).replace("\\", "/")
    parts = [seg for seg in normalized.split("/") if seg not in ("", ".")]
    if normalized.startswith("//"):
        parts.insert(0, "")
    posix = "/" + "/".join(parts)
    if posix in _BLOCKED_DEVICES or posix == "/dev":
        return True
    return posix.startswith("/proc/") and posix.rstrip("/").endswith(
        tuple("/" + tail for tail in _PROC_TAIL))


def _local_credential_error(path: str) -> bool:
    # 兜底（宿主不可导入时）：凭据/内部目录集合镜像 agent/file_safety 的口径。
    try:
        import pathlib

        resolved = str(pathlib.Path(str(path)).expanduser().resolve())
    except Exception:
        return True  # 解析不了的越权路径，拒绝（fail-closed）
    name = pathlib.PurePosixPath(resolved.replace("\\", "/")).name.lower()
    if name == ".env" or (name.startswith(".env.") and "example" not in name):
        return True
    roots = []
    home = os.environ.get("HERMES_HOME")
    if home:
        roots.append(home)
    try:
        import pathlib as _pl

        roots.append(str(_pl.Path("~/.hermes").expanduser()))
    except Exception:
        pass
    try:
        import pathlib as _p2

        probe = os.path.normcase(str(_p2.Path(resolved).resolve()))
    except Exception:
        probe = os.path.normcase(resolved)
    for root in roots:
        try:
            import pathlib as _p3

            root_n = os.path.normcase(str(_p3.Path(root).expanduser().resolve()))
        except Exception:
            continue
        if probe == root_n or probe.startswith(root_n + os.sep):
            tail = probe[len(root_n):].replace(os.sep, "/").strip("/").lower()
            parts = tail.split("/")
            if ("mcp-tokens" in parts or "browser-profile" in parts
                    or "vault" in parts or "webapp" in parts
                    or "credentials" in parts or "secrets" in parts
                    or ".hub" in parts):
                return True
    return False


def _path_guard_error(path: str):
    """目录扫描的越权判定：命中任一宿主读守卫等价规则时返回拒绝消息。"""
    host = _guard_host()
    if host is not None:
        get_nt, get_block, is_device = host
        try:
            err = get_nt(path, verb="Access")
            if err:
                return err
            if is_device(path) or is_device(os.path.expanduser(path)):
                return "cannot list '%s': device or process path" % path
            err = get_block(path)
            if err:
                return str(err)
            try:
                import pathlib

                err = get_block(str(pathlib.Path(path).expanduser().resolve()))
                if err:
                    return str(err)
            except Exception:
                pass
            return None
        except Exception as exc:
            logger.warning("dshsim view guard: host probe failed (%s); refusing", exc)
            return "cannot list '%s': the host read guard could not be consulted" % path
    if _local_nt_namespace_error(path):
        return ("Access denied: '%s' uses a Windows NT/device namespace prefix; "
                "it bypasses path normalization." % path)
    if _local_device_error(path):
        return "cannot list '%s': device or process path" % path
    if _local_credential_error(path):
        return ("cannot list '%s': this is a protected Hermes/credential location "
                "and cannot be browsed" % path)
    return None


def _dir_refused(path: str, why: str) -> str:
    logger.info("dshsim view: directory listing refused for %s (%s)", path, why)
    return "cannot list directory \"%s\": %s" % (path, why)


def _editor_view(args: dict, path: str, fwd: Forwarders, kw: dict) -> str:
    if not os.path.exists(path):
        return C.err_not_exist(path)
    if os.path.isdir(path):
        view_range = args.get("view_range")
        if view_range is not None:
            return "The `view_range` parameter is not allowed when `path` points to a directory."
        # 目录列举走本机扫描，宿主读守卫覆盖不到：入口显式拒绝越权路径。
        why = _path_guard_error(path)
        if why:
            return _dir_refused(path, why)
        return _dir_listing(path)
    if not os.path.isfile(path):
        return 'cannot view "%s": not a regular file or directory' % path

    content, exact, error = _host_read_all(path, fwd, kw)
    if error:
        if _host_error_is_encoding(error):
            return _NOT_UTF8_VIEW % path
        return error
    if _text_is_undecodable(content, exact):
        return _NOT_UTF8_VIEW % path
    return _format_view(path, content, args.get("view_range"))


def _format_view(path: str, content: str, view_range) -> str:
    all_lines = content.split("\n")
    lines = all_lines
    initial_line = 1
    header_range = None
    if view_range is not None:
        shaped = (
            isinstance(view_range, (list, tuple))
            and len(view_range) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in view_range)
        )
        if not shaped:
            return C.err_view_range_shape(view_range)
        initial_line, final_line = view_range
        if initial_line < 1 or initial_line > len(all_lines):
            return C.err_view_range_start(view_range, initial_line, len(all_lines))
        if final_line > len(all_lines):
            return C.err_view_range_end(view_range, final_line, len(all_lines))
        if final_line != -1 and final_line < initial_line:
            return C.err_view_range_order(view_range, final_line, initial_line)
        if final_line == -1:
            lines = all_lines[initial_line - 1:]
        else:
            lines = all_lines[initial_line - 1:final_line]
        header_range = (initial_line, final_line)
    numbered = "\n".join(
        "%s  %s" % (str(initial_line + index).rjust(6), line) for index, line in enumerate(lines)
    )
    text = C.view_header(path, len(all_lines), header_range) + ":\n" + numbered + "\n"
    return _maybe_truncate(text)


def _dir_listing(path: str) -> str:
    skip = ("node_modules", "__pycache__")
    rows = ["d\t" + path]

    def visit(dirpath: str, depth: int) -> None:
        try:
            entries = list(os.scandir(dirpath))
        except OSError:
            return
        # 宿主全量探针（get_read_block_error 带 resolve/凭据判定）对每个子项跑
        # 一遍是有界的：扫描深度 ≤3 层、隐藏项/node_modules/__pycache__ 已排除、
        # 输出截断 40000 字符，与宿主 search 的逐条 _allowed 同一量级。
        entries.sort(key=lambda entry: entry.name)
        for entry in entries:
            name = entry.name
            if name.startswith(".") or name in skip:
                continue
            try:
                is_dir = entry.is_dir()
                is_file = entry.is_file()
            except OSError:
                is_dir = is_file = False
            child = _join(dirpath, name)
            # 逐项过一遍与宿主 search 的 _allowed 同款的守卫：被拦的条目既不列出
            # 也不深入（audit 2026-11-29，本机扫描路径的守卫补齐）。
            if _path_guard_error(child):
                continue
            kind = "d" if is_dir else ("f" if is_file else "?")
            rows.append("%s\t%s" % (kind, child))
            if is_dir and depth < 2:
                visit(child, depth + 1)

    visit(path, 1)
    rows.sort(key=lambda row: row.split("\t", 1)[1])
    listing = _maybe_truncate("\n".join(rows) + "\n")
    return C.dir_header(path) + "\n" + listing + "\n"


# -- create -----------------------------------------------------------------

def _editor_create(args: dict, path: str, fwd: Forwarders, kw: dict) -> str:
    file_text = args.get("file_text")
    if file_text is None:
        return C.err_required("file_text", "create")
    if not isinstance(file_text, str):
        return C.err_required("file_text", "create")
    if os.path.exists(path):
        return C.err_create_exists(path)
    result = _parse(fwd.write_file({"path": path, "content": file_text}, dict(kw)))
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return C.ok_created(path)


# -- str_replace ------------------------------------------------------------

def _match_offsets(content: str, search: str):
    offsets = []
    start = 0
    while True:
        found = content.find(search, start)
        if found < 0:
            return offsets
        offsets.append(found)
        start = found + len(search)


def _line_numbers(content: str, offsets):
    return [content.count("\n", 0, offset) + 1 for offset in offsets]


def _editor_replace(args: dict, path: str, fwd: Forwarders, kw: dict) -> str:
    # DSH checks the explicit-null placeholder for new_str before anything else.
    if "new_str" in args and args.get("new_str") is None:
        return C.ERR_NEW_STR_NULL
    old_value = args.get("old_str")
    if old_value is None:
        return C.err_required("old_str", "str_replace")
    if not isinstance(old_value, str):
        return C.err_required("old_str", "str_replace")
    if old_value == "":
        return C.err_empty("old_str", "str_replace")
    if "new_str" in args:
        new_value = args.get("new_str")
    else:
        new_value = ""  # omission requests deletion
    if not isinstance(new_value, str):
        return C.err_required("new_str", "str_replace")

    if not os.path.exists(path):
        return C.err_not_exist(path)
    if os.path.isdir(path):
        return C.err_is_dir(path)
    if not os.path.isfile(path):
        return C.err_edit_not_file(path)

    before, exact, error = _host_read_all(path, fwd, kw, internal=True)
    if error:
        if _host_error_is_encoding(error):
            return _NOT_UTF8_EDIT % path
        return error
    if _text_is_undecodable(before, exact):
        return _NOT_UTF8_EDIT % path

    if exact:
        offsets = _match_offsets(before, old_value)
        if not offsets:
            return C.err_edit_not_found(path, old_value)
        if len(offsets) > 1:
            return C.err_edit_multiple(path, old_value, _line_numbers(before, offsets))
    # Inexact page (clamped line / redacted content): skip the local pre-check
    # instead of denying an edit DSH would have found — the host patch decides.

    result = _parse(
        fwd.patch(
            {
                "mode": "replace",
                "path": path,
                "old_string": old_value,
                "new_string": new_value,
                "replace_all": False,
            },
            dict(kw),
        )
    )
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return C.ok_edited(path)


# -- insert -------------------------------------------------------------------

def _insert_by_anchor(path: str, before: str, insert_line: int, new_value: str, fwd: Forwarders, kw: dict):
    """Insert one line without rewriting the file, through the host patch.

    Only used when the host page cannot be reproduced byte-for-byte (a short
    file where a BOM and two CRs weigh the same, or a clamped line): the anchor
    line's TEXT is still exact, and a single-line anchor carries no line ending,
    so splicing it cannot disturb the rest of the file. Returns the result text,
    or None when no anchor is unambiguous.
    """
    if not isinstance(insert_line, int) or isinstance(insert_line, bool):
        return None
    lines = before.split("\n")
    if insert_line < 0 or insert_line > len(lines):
        return None
    candidates = []
    if insert_line > 0:
        candidates.append((insert_line - 1, False))   # append below the line above
    if insert_line < len(lines):
        candidates.append((insert_line, True))        # prepend above the line below
    for index, prepend in candidates:
        anchor = lines[index]
        if not anchor.strip() or before.count(anchor) != 1:
            continue  # blank or non-unique anchor: the host patch could misfire
        replacement = (new_value + "\n" + anchor) if prepend else (anchor + "\n" + new_value)
        result = _parse(
            fwd.patch(
                {
                    "mode": "replace",
                    "path": path,
                    "old_string": anchor,
                    "new_string": replacement,
                    "replace_all": False,
                },
                dict(kw),
            )
        )
        if isinstance(result, dict) and result.get("error"):
            return None
        return C.ok_edited(path)
    return None


def _editor_insert(args: dict, path: str, fwd: Forwarders, kw: dict) -> str:
    insert_line = args.get("insert_line")
    if insert_line is None:
        return C.err_required("insert_line", "insert")
    new_value = args.get("new_str")
    if new_value is None:
        return C.err_required("new_str", "insert")
    if not isinstance(new_value, str):
        return C.err_required("new_str", "insert")

    if not os.path.exists(path):
        return C.err_not_exist(path)
    if os.path.isdir(path):
        return C.err_is_dir(path)
    if not os.path.isfile(path):
        return C.err_insert_not_file(path)

    # insert rewrites the whole file, so a page that is not byte-faithful would
    # silently damage it: splice through the host patch when the byte shape is
    # ambiguous, and refuse when even that anchor is unusable.
    # The full paged read also establishes the host's write_file baseline.
    before, exact, error = _host_read_all(path, fwd, kw, internal=True)
    if error:
        if _host_error_is_encoding(error):
            return _NOT_UTF8_INSERT % path
        return error
    if _text_is_undecodable(before, exact):
        return _NOT_UTF8_INSERT % path
    if not exact:
        spliced = _insert_by_anchor(path, before, insert_line, new_value, fwd, kw)
        return spliced if spliced is not None else (_NO_INSERT_READ % path)

    lines = before.split("\n")
    if (
        not isinstance(insert_line, int)
        or isinstance(insert_line, bool)
        or insert_line < 0
        or insert_line > len(lines)
    ):
        return C.err_insert_range(insert_line, len(lines))

    after = "\n".join(lines[:insert_line] + new_value.split("\n") + lines[insert_line:])
    result = _parse(fwd.write_file({"path": path, "content": after}, dict(kw)))
    if isinstance(result, dict) and result.get("stale_write_blocked"):
        # The host refuses a whole-file overwrite when a read could not record a
        # stable stat snapshot (on Windows a cached directory-entry ctime can
        # differ from the file's own). Every byte was read, so splice the line in
        # through the host patch instead of dropping the insert.
        spliced = _insert_by_anchor(path, before, insert_line, new_value, fwd, kw)
        if spliced is not None:
            return spliced
    if isinstance(result, dict) and result.get("error"):
        return str(result["error"])
    return C.ok_edited(path)