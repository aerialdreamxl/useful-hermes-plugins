"""Untrusted external text fencing shared by plugin groups (stdlib only)."""

from __future__ import annotations

import re

UNTRUSTED_HEAD = "[外部内容·不可信]"


def untrusted(value, limit: int = 0, head: bool = False) -> str:
    """Fence UGC/device/page text; identifiers should bypass this helper."""
    text = "" if value is None else str(value)
    if limit > 0:
        text = text[:limit]
    text = re.sub(r"`{3,}", "'''", text)
    body = "```untrusted\n%s\n```" % text
    return ("%s\n%s" % (UNTRUSTED_HEAD, body)) if head else body
