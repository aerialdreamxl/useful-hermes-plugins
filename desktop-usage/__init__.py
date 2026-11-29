"""desktop-usage — agent-side stub.

All functionality lives in two sibling surfaces:

- ``dashboard/plugin_api.py`` — read-only FastAPI router over ``state.db``
  (per-day usage rows, per-(day,model,task) rows, message hour histogram),
  mounted at ``/api/plugins/desktop-usage/``.
- ``desktop/plugin.js`` — the composer-underside dock + the sidebar Usage
  page (stat cards / 26-week heatmap / model tab).

Nothing is registered on the agent side; ``register`` is intentionally a
no-op, but the module must exist for the directory plugin loader.
"""

from __future__ import annotations


def register(ctx) -> None:  # noqa: ARG001 — loader contract
    return None
