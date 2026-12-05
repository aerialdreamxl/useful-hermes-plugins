# -*- coding: utf-8 -*-
"""Binds the translation layer to the real Hermes tool handlers.

Imports are lazy (inside :func:`make_forwarders`) so the plugin package — and
its unit suite — stays importable without the Hermes runtime. Handlers are the
same functions the Hermes tool registry exposes, invoked with the same
``**kwargs`` context the executor hands a tool dispatch, so read-tracking,
write guards, approvals and terminal bookkeeping keep working exactly as for a
native tool call.

Audit note (2026-11-29, 本机目录访问): forwarding through these handlers IS the
guarded path — ``read_file_tool`` / ``write_file_tool`` / ``patch_tool`` run the
host's full guard chain (NT/device namespace, device+proc blocklist, Hermes
internal denylist, credential-store paths, binary guard, read-before-write),
so no additional path filtering belongs here. The plugin's own un-guarded
surface is the local ``os.path``/``os.scandir`` pre-check in translate.py;
that is now guarded at the entry (``_path_guard_error`` + the NT-namespace
refusal in ``handle_editor``, which fires BEFORE the first local ``stat``).

Forwarded handlers:
* ``bash``               -> ``tools.terminal_tool._handle_terminal``
* ``str_replace_editor`` -> ``tools.file_tools._handle_read_file`` / ``_handle_write_file`` / ``_handle_patch``
"""

from __future__ import annotations
import json

from .translate import Forwarders


def make_forwarders() -> Forwarders:
    from tools.terminal_tool import _handle_terminal  # type: ignore
    from tools.file_tools import _handle_patch, _handle_read_file, _handle_write_file  # type: ignore

    def terminal(args: dict, kw: dict) -> str:
        return _handle_terminal(dict(args), **dict(kw))

    def read_file(args: dict, kw: dict) -> str:
        return _handle_read_file(dict(args), **dict(kw))

    def write_file(args: dict, kw: dict) -> str:
        return _handle_write_file(dict(args), **dict(kw))

    def patch(args: dict, kw: dict) -> str:
        return _handle_patch(dict(args), **dict(kw))

    return Forwarders(terminal=terminal, read_file=read_file, write_file=write_file, patch=patch)


#: Forwarders field -> the host tool name the session must have live for it.
FIELD_HOST_TOOLS = {"terminal": "terminal", "read_file": "read_file",
                    "write_file": "write_file", "patch": "patch"}


def scoped(base: Forwarders, hosts) -> Forwarders:
    """Per-call view of the forwarders: only host tools live-granted RIGHT NOW.

    The registered wrappers build one of these per simulated call from
    ``inject.capability_hosts`` (audit 2026-11-30: 逐子动作只走已授权底层). An
    ungranted field answers with a host-style error JSON instead of touching
    the tool, so in-handler fallbacks (e.g. insert's anchor splice onto patch)
    degrade honestly instead of expanding the grant.
    """
    def refuse(field: str, host: str):
        def call(args: dict, kw: dict) -> str:
            return json.dumps({"error": (
                "hermes-dsh-simulator: the host tool '%s' backing '%s' is not authorized "
                "for this call (live surface re-check refused it)" % (host, field))})
        return call

    bound = {}
    for field, host in FIELD_HOST_TOOLS.items():
        original = getattr(base, field)
        bound[field] = original if host in hosts else refuse(field, host)
    return Forwarders(**bound)