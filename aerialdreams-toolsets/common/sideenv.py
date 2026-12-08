"""Isolated PM side-environments and secret-safe JSON workers (stdlib only)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Optional


_BASE_ENV = (
    "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "HOME", "TMPDIR", "LANG",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERPROFILE", "APPDATA",
    "LOCALAPPDATA", "TEMP", "TMP",
)
_NETWORK_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
)


def child_env() -> dict:
    """Whitelist a child environment; never copy provider credentials wholesale."""
    env = {key: __import__("os").environ[key] for key in _BASE_ENV + _NETWORK_ENV
           if key in __import__("os").environ}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _normalize(requirements: list) -> list:
    """Canonical requirement strings the way PM records them in active.json."""
    try:
        from packaging.requirements import Requirement

        return sorted({str(Requirement(item)) for item in requirements})
    except Exception:
        return sorted({str(item) for item in requirements})


def requirements_current(interpreter: str, requirements: list) -> bool:
    """True only when the selected generation was built for exactly these requirements.

    The layout is ``<env root>/gen-*/venv[/Scripts]/python``; ``active.json``
    sits at the env root and records the normalized requirement list.
    """
    try:
        record = json.loads((Path(interpreter).parents[3] / "active.json").read_text(encoding="utf-8-sig"))
        return record.get("requirements") == _normalize(requirements)
    except Exception:
        return False


def environment_interpreter(name: str, requirements: list, *, allow_install: bool,
                            root: Optional[Path] = None, timeout: int = 1800) -> Optional[str]:
    """Return a PM side-env Python built for exactly ``requirements``.

    An existing environment is reused only when its recorded requirements match;
    PM otherwise builds a new generation (``allow_install``) or None is returned.
    """
    from pm import environment_python, ensure_environment

    found = environment_python(name, root=root)
    if found is not None and Path(found).is_file() and requirements_current(str(found), requirements):
        return str(found)
    if not allow_install:
        return None
    ensure_environment(name, list(requirements), root=root, explicit=True, timeout=timeout)
    found = environment_python(name, root=root)
    return str(found) if found is not None and Path(found).is_file() else None


def run_worker(interpreter: str, script: str, payload: dict, timeout: int = 90) -> dict:
    """Run a trusted plugin worker with JSON over stdio, never secrets in argv."""
    command = [interpreter, "-I", "-X", "utf8=1", script]
    result = subprocess.run(
        command,
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        env=child_env(),
    )
    stdout = (result.stdout or b"").decode("utf-8", "replace")
    stderr = (result.stderr or b"").decode("utf-8", "replace")
    data = None
    for line in reversed(stdout.splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict):
            data = candidate
            break
    if result.returncode != 0 or data is None:
        tail = stderr.strip().splitlines()[-1:] or ["worker exited without JSON"]
        raise RuntimeError("side-env worker failed: %s" % tail[0][:300])
    return data
