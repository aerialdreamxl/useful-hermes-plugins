"""``android-utils`` group: aggregated ``androiduse`` (tap/swipe/text/key/dump).

One tool over ``adb shell input`` + ``uiautomator dump``. Every action needs an
explicit legal ``serial``; tap/swipe/text/key are device writes and go through
the existing per-call host human approval (``android._run_write``) with the
final adb argv shown to the reviewer. ``dump`` is read-only (no approval, no
sdcard file) and returns bounded, fenced XML.
"""

from __future__ import annotations

import os
import re
import subprocess

from ..common.text import untrusted
from ..common.util import err, ok
from . import android as _android

TOOLSET = "android-utils"

_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")
_ACTIONS = ("tap", "swipe", "text", "key", "dump")

MAX_COORD = 10000                 # px; any phone/tablet panel is far below this
DURATION_MIN, DURATION_MAX, DURATION_DEFAULT = 10, 10000, 300   # ms
MAX_TEXT = 200                    # chars per input text
_DIGITS = re.compile(r"[0-9]{1,5}")
# Printable ASCII that is inert for adb's remote sh and for `input text`:
# no quotes, backslash, $, backtick, glob/brace, ;|&<>, #% ~ ! ^ (controls rejected separately).
_TEXT_OK = re.compile(r"[A-Za-z0-9 ._@:,+/=-]+")
# Explicit KeyEvent names accepted by `input keyevent` (no numeric codes, no KEYCODE_ prefix).
KEYS = frozenset((
    "HOME", "BACK", "MENU", "APP_SWITCH", "SEARCH", "ASSIST", "NOTIFICATION",
    "DPAD_UP", "DPAD_DOWN", "DPAD_LEFT", "DPAD_RIGHT", "DPAD_CENTER",
    "ENTER", "TAB", "SPACE", "DEL", "FORWARD_DEL", "ESCAPE", "INSERT",
    "MOVE_HOME", "MOVE_END", "PAGE_UP", "PAGE_DOWN",
    "CUT", "COPY", "PASTE", "SELECT_ALL",
    "MEDIA_PLAY_PAUSE", "MEDIA_PLAY", "MEDIA_PAUSE", "MEDIA_STOP", "MEDIA_NEXT",
    "MEDIA_PREVIOUS", "MEDIA_FAST_FORWARD", "MEDIA_REWIND", "HEADSETHOOK",
    "VOLUME_UP", "VOLUME_DOWN", "VOLUME_MUTE", "MUTE",
    "POWER", "WAKEUP", "SLEEP", "BRIGHTNESS_UP", "BRIGHTNESS_DOWN",
    "EXPLORER", "REFRESH", "FOCUS",
))


def _int_arg(value, label: str, low: int, high: int):
    """Bounded non-negative integer: int (not bool) or plain digit string."""
    if isinstance(value, bool):
        return "", "%s 必须是 %d-%d 的整数" % (label, low, high)
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and _DIGITS.fullmatch(value):
        number = int(value)
    else:
        return "", "%s 必须是 %d-%d 的整数（拒绝 %s）" % (label, low, high, repr(value)[:40])
    if not low <= number <= high:
        return "", "%s 超出范围 %d-%d：%d" % (label, low, high, number)
    return str(number), ""


def _has_control(value: str) -> bool:
    """Any C0/C1 control or whitespace-other-than-space in the raw value."""
    return any(ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F or (ch.isspace() and ch != " ")
               for ch in value)


def _text_arg(value):
    """Restricted ASCII text, single-quoted for the device shell; '' on error."""
    if not isinstance(value, str):
        return "", "text 必须是字符串"
    if _has_control(value):
        return "", "text 含控制字符/换行/制表符，拒绝"
    text = value.strip()
    if not text:
        return "", "text 不能为空"
    if len(text) > MAX_TEXT:
        return "", "text 过长（最多 %d 字符）" % MAX_TEXT
    if any(ord(ch) > 0x7E for ch in text):
        return "", "text 仅允许可打印 ASCII（拒绝非 ASCII）"
    if text.startswith("-") or not _TEXT_OK.fullmatch(text):
        return "", "text 含不允许的字符（引号、反斜杠、shell 元字符、% 或选项前缀）"
    return "'" + text + "'", ""


def _key_arg(value):
    if not isinstance(value, str):
        return "", "key 必须是白名单按键名字符串"
    if _has_control(value):
        return "", "key 含控制字符，拒绝"
    key = value.strip().upper()
    if key not in KEYS:
        return "", "key 不在允许的按键白名单内：%s" % repr(value)[:40]
    return key, ""


def _serial_of(args: dict):
    raw = args.get("serial")
    if not isinstance(raw, str) or not raw or any(ch.isspace() for ch in raw):
        return "", "androiduse 必须显式指定合法 serial（不能为空或含空白）"
    if len(raw) > 64 or not _SERIAL.fullmatch(raw):
        return "", "androiduse serial 非法（须以字母数字开头，仅含 A-Z a-z 0-9 _ . : -）"
    return raw, ""


def _adb_ok(adb: str) -> str:
    if not os.path.exists(adb) and not _android.shutil.which(adb):
        return "未找到 adb（PATH，或用 AERIALDREAMS_ADB 指向可执行文件）"
    return ""


TIMEOUT_MIN, TIMEOUT_MAX, TIMEOUT_DEFAULT = 5, 600, 60   # seconds


def _timeout_of(args: dict):
    """Integer seconds (int or digit string), clamped to 5-600; junk types are rejected."""
    value = args.get("timeout")
    if value is None or value == "":
        return TIMEOUT_DEFAULT, ""
    parsed, error = _int_arg(value, "timeout", 0, 10 ** 9)
    if error:
        return 0, "timeout 必须是整数秒（5-600）"
    return min(max(int(parsed), TIMEOUT_MIN), TIMEOUT_MAX), ""


def _android_use(args: dict, **kwargs) -> str:
    action = args.get("action")
    action = action.strip().lower() if isinstance(action, str) else ""
    if action not in _ACTIONS:
        return err("action 不支持：" + repr(args.get("action"))[:80])
    serial, serial_error = _serial_of(args)
    if serial_error:
        return err(serial_error)
    adb = _android._adb_bin()
    adb_error = _adb_ok(adb)
    if adb_error:
        return err(adb_error)
    timeout, timeout_error = _timeout_of(args)
    if timeout_error:
        return err(timeout_error)
    base = [adb, "-s", serial]
    try:
        if action == "dump":
            return _dump(adb, serial, args, timeout)
        operands, bad = _operands(action, args)
        if bad:
            return err(bad)
        argv = base + ["shell", "input"] + operands
        r = _android._run_write("androiduse", action, serial, argv, timeout)
        if r.returncode != 0:
            return err("adb input %s 失败：%s" % (action, _android._tail(r, 400)))
        return ok({"action": action, "serial": serial, "exit_code": r.returncode,
                   "output": untrusted(_android._tail(r, 400))})
    except subprocess.TimeoutExpired:
        return err("androiduse %s 超时（%ss）" % (action, timeout))
    except Exception as e:
        return err("androiduse %s: %s: %s" % (action, type(e).__name__, str(e)[:300]))


def _operands(action: str, args: dict):
    """Validate every operand BEFORE the approval card; returns (argv tail, error)."""
    if action == "tap":
        x, ex = _int_arg(args.get("x"), "x", 0, MAX_COORD)
        y, ey = _int_arg(args.get("y"), "y", 0, MAX_COORD)
        return _join(("tap", x, y), (ex, ey))
    if action == "swipe":
        parts, errors = ["swipe"], []
        for label in ("x1", "y1", "x2", "y2"):
            value, error = _int_arg(args.get(label), label, 0, MAX_COORD)
            parts.append(value)
            errors.append(error)
        if args.get("duration") is None:
            parts.append(str(DURATION_DEFAULT))
        else:
            value, error = _int_arg(args.get("duration"), "duration", DURATION_MIN, DURATION_MAX)
            parts.append(value)
            errors.append(error)
        return _join(parts, errors)
    if action == "text":
        text, error = _text_arg(args.get("text"))
        return _join(["text", text], (error,))
    if action == "key":
        key, error = _key_arg(args.get("key"))
        return _join(["keyevent", key], (error,))
    return [], "action 不支持：" + action


def _join(parts, errors):
    bad = [e for e in errors if e]
    if bad:
        return [], bad[0]
    return list(parts), ""


DUMP_DEFAULT_CHARS, DUMP_MAX_CHARS = 20000, 60000
_NODE_TAG = re.compile(r"<node\b[^>]*>")
_HIERARCHY = re.compile(r"<\?xml.*?</hierarchy>", re.S)


def _mask_passwords(xml: str) -> str:
    """Blank text/content-desc of password nodes so secrets never leave the device."""
    def blank(m):
        tag = m.group(0)
        if 'password="true"' in tag:
            tag = re.sub(r'\stext="[^"]*"', ' text=""', tag)
            tag = re.sub(r'\scontent-desc="[^"]*"', ' content-desc=""', tag)
        return tag
    return _NODE_TAG.sub(blank, xml)


def _dump(adb: str, serial: str, args: dict, timeout: int) -> str:
    """Read-only: ``exec-out uiautomator dump /dev/tty`` (no sdcard file, no approval)."""
    bound, bound_error = _int_arg(
        DUMP_DEFAULT_CHARS if args.get("max_chars") is None else args.get("max_chars"),
        "max_chars", 1, 10 ** 9)
    if bound_error:
        return err(bound_error)
    bound = min(int(bound), DUMP_MAX_CHARS)   # a bound is clamped, never trusted blindly
    r = _android._run([adb, "-s", serial, "exec-out", "uiautomator", "dump", "/dev/tty"],
                      timeout=timeout)
    text = (r.stdout or b"").decode("utf-8", "replace").replace("\r", "")
    match = _HIERARCHY.search(text)
    if not match:
        return err("uiautomator dump 未返回 hierarchy（设备可能锁屏/无前台窗口、uiautomator "
                   "不可用或未授权）：%s" % _android._tail(r, 200))
    xml = _mask_passwords(match.group(0))
    truncated = len(xml) > bound
    xml = xml[:bound]
    return ok({"action": "dump", "serial": serial, "max_chars": bound,
               "chars": len(xml), "truncated": truncated,
               "xml": untrusted(xml, head=True)})


_TOOLS = [
    ("androiduse", _android_use, {
        "action": {"type": "string", "enum": list(_ACTIONS),
                   "description": "tap: 点击；swipe: 滑动；text: 输入文本；key: 按键；dump: 读取界面层级"},
        "serial": {"type": "string", "description": "设备序列号；所有 action 必填"},
        "x": {"type": "integer", "description": "tap: X 坐标（0-10000）"},
        "y": {"type": "integer", "description": "tap: Y 坐标（0-10000）"},
        "x1": {"type": "integer", "description": "swipe: 起点 X"},
        "y1": {"type": "integer", "description": "swipe: 起点 Y"},
        "x2": {"type": "integer", "description": "swipe: 终点 X"},
        "y2": {"type": "integer", "description": "swipe: 终点 Y"},
        "duration": {"type": "integer", "description": "swipe: 时长毫秒 10-10000，默认 300"},
        "text": {"type": "string", "description": "text: 受限 ASCII 文本（≤200 字符，无引号/shell 元字符/控制字符）"},
        "key": {"type": "string", "enum": sorted(KEYS), "description": "key: 白名单按键名"},
        "max_chars": {"type": "integer", "description": "dump: 返回 XML 上限字符数（默认 20000，最大 60000）"},
        "timeout": {"type": "integer", "description": "超时秒数（默认 60）"},
    }, ["action", "serial"],
     "Android 界面操作：tap/swipe/text/key/dump。tap/swipe/text/key 需 serial 并由宿主逐次人工审批；dump 只读。"),
]


def register(ctx) -> None:
    for name, handler, props, required, desc in _TOOLS:
        schema = {"name": name, "description": desc,
                  "parameters": {"type": "object", "properties": props,
                                 "required": required}}
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema,
                          handler=handler, description=desc, emoji="📱")
