"""delegator-route: per-task model routing delegation backend (PROMPT.md v1.1).

Adds a `route` object parameter to ``delegate_task``'s ``tasks[]`` items::

    {"provider": "<hermes provider id>", "model": "<model name>", "effort": "high"}

``effort`` maps to the core route key ``reasoning_effort``. A task without
``route`` takes the default route (the ``delegation`` config section), exactly
like the bundled ``default`` backend.

Settings live at ``plugins.entries.custom-plugins/delegator-route.settings``::

    providers:
      <provider-id>:
        max_batch: <positive int, 0 or unset = no extra cap>

``max_batch`` is parsed and validated here (PROMPT D9: positive integer, 0 or
unset = no extra limit; bool/float/negative/string/extra keys are config
errors) and exposed via :meth:`provider_limits`. Enforcement is the core
Gateway-level governor's job (PROMPT D10, concurrency phase); this plugin only
supplies the table and refuses routes whose provider has an invalid entry.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from agent.delegation_provider import DelegationProvider, DelegationRouteError

logger = logging.getLogger(__name__)

BACKEND_NAME = "delegator-route"
PLUGIN_ID = "custom-plugins/delegator-route"

_EFFORT_CHOICES = ("none", "low", "medium", "high", "xhigh", "max", "ultra")
_ROUTE_FIELDS = frozenset({"provider", "model", "effort"})

# A missing settings key is distinct from an explicit null (invalid in settings).
_UNSET = object()

_SETTINGS_POINTER = f"plugins.entries.{PLUGIN_ID}.settings.providers"


def _validate_max_batch(provider_id: str, entry: Any) -> tuple[Optional[int], Optional[str]]:
    """One ``providers.<id>`` entry -> (limit, error). ``limit`` None = no extra cap.

    PROMPT D9: only a positive int or 0/unset is legal; bool is checked before
    int because ``bool`` subclasses ``int`` in Python.
    """
    if not isinstance(entry, Mapping):
        return None, f"entry for provider '{provider_id}' must be an object like {{'max_batch': 4}} (got {type(entry).__name__})"
    extra = sorted(str(k) for k in set(entry) - {"max_batch"})
    if extra:
        return None, f"entry for provider '{provider_id}' has unknown keys {extra}; only 'max_batch' is accepted"
    value = entry.get("max_batch", _UNSET)
    if value is _UNSET:
        return None, None
    if isinstance(value, bool) or not isinstance(value, int):
        return None, f"max_batch for provider '{provider_id}' must be a positive integer or 0 (got {value!r})"
    if value < 0:
        return None, f"max_batch for provider '{provider_id}' must not be negative (got {value})"
    return (value or None), None


def _reject_ambiguous_name(name, config):
    """The host takes the first matching named entry; refuse if the spelling names two different entries."""
    from hermes_cli.config_providers import get_compatible_custom_providers, providers_dict_to_custom_providers
    from hermes_cli.providers import custom_provider_aliases

    spelling = name.replace(' ', '-')
    matches = []
    entries = providers_dict_to_custom_providers(config.get('providers'))
    entries += get_compatible_custom_providers({**config, 'providers': {}})
    for entry in entries:
        label, key = entry.get('name', ''), entry.get('provider_key', '')
        if spelling in custom_provider_aliases(label, key):
            matches.append(entry)
    if len(matches) > 1:
        raise DelegationRouteError(f'Named provider {name!r} is ambiguous; choose a unique provider key or rename the conflicting entry.')


def _provider_identity(provider, config):
    """Return (canonical identity, resolver input, configured endpoint) without resolving credentials."""
    from hermes_cli import auth, runtime_provider as runtime
    from hermes_cli.providers import custom_provider_slug
    from hermes_cli.runtime_provider_custom import named_custom_provider_config_path

    name = provider.strip().lower()
    if name == 'auto':
        raise DelegationRouteError("route.provider 'auto' does not identify a supplier; omit route for the default.")
    path = named_custom_provider_config_path(name, config)
    if path:
        _reject_ambiguous_name(name, config)
        section, key = path
        entry = config[section][key]
        identity = custom_provider_slug(entry.get('name', ''), key if section == 'providers' else entry.get('provider_key', ''))
        _reject_ambiguous_name(identity, config)
        url = entry.get('api') or entry.get('url') or entry.get('base_url')
        return (identity, identity, url)
    if name in runtime._LLAMACPP_ALIASES:
        return ('llamacpp', name, None)
    if name in runtime._VERTEX_NAMES:
        return ('vertex', name, None)
    if name == 'moa':
        return ('moa', name, None)
    expanded, endpoint = runtime.expand_direct_api_alias(name, None)
    if expanded != name and endpoint:
        return (name, name, endpoint)
    try:
        identity = auth.resolve_provider(name)
    except auth.AuthError as exc:
        raise DelegationRouteError(f'Unknown or unconfigured route.provider {name!r}; choose a Hermes provider ID.') from exc
    if identity in ('auto', 'custom'):
        raise DelegationRouteError(f'route.provider {name!r} needs a named endpoint; use custom:<name> or omit route.')
    return (identity, name, None)


def _check_runtime_identity(identity, requested, expected_url, model):
    """Validate the resolver's result, leaving the credential bundle to Hermes."""
    from hermes_cli import runtime_provider as runtime
    from hermes_cli.left_core_migration import installs_held
    from hermes_cli.models import normalize_opencode_base_url, opencode_provider_family
    from hermes_cli.route_identity import normalize_route_base_url
    from utils import base_url_host_matches

    try:
        with installs_held(), runtime.deferred_token_mint():
            resolved = runtime.resolve_runtime_provider(requested=requested, target_model=model)
    except Exception as exc:
        raise DelegationRouteError(f'Cannot resolve {identity!r}; check that its Hermes route and credentials are available.') from exc

    actual = str(resolved.get('provider') or '').strip().lower()
    url = resolved.get('base_url')
    expected = 'custom' if expected_url or identity == 'llamacpp' else identity
    if actual != expected or (identity != 'openrouter' and not expected_url and base_url_host_matches(url or '', 'openrouter.ai')):
        raise DelegationRouteError(f'Explicit route {identity!r} resolved to a different provider ({actual or "unknown"}); task not started.')
    if expected_url:
        family = opencode_provider_family(requested)
        if family:
            expected_url = normalize_opencode_base_url(family, resolved.get('api_mode'), expected_url)
        if normalize_route_base_url(url) != normalize_route_base_url(expected_url):
            raise DelegationRouteError(f'Explicit route {identity!r} resolved to a different endpoint; task not started.')
    if not url and not resolved.get('command') and identity not in ('vertex', 'bedrock'):
        raise DelegationRouteError(f'Explicit route {identity!r} has no endpoint; task not started.')


def _canonical_settings(keys, limits, invalid, config):
    """Use the same identity for the limits and the errors, with no last-write-wins collision."""
    canonical_limits, canonical_invalid, seen = {}, {}, {}
    for key in keys:
        if not isinstance(key, str) or not key.strip():
            canonical_invalid[str(key)] = invalid[str(key)]
            continue
        try:
            identity, _, _ = _provider_identity(key, config)
        except DelegationRouteError as exc:
            canonical_invalid[key] = invalid.get(key) or str(exc)
            continue
        if identity in seen:
            canonical_limits.pop(identity, None)
            canonical_invalid[identity] = f'duplicate settings keys {seen[identity]!r} and {key!r} for {identity!r}'
            continue
        seen[identity] = key
        if key in invalid:
            canonical_invalid[identity] = invalid[key]
        elif key in limits:
            canonical_limits[identity] = limits[key]
    return (canonical_limits, canonical_invalid)


def parse_providers(providers: Any) -> tuple[dict[str, int], dict[str, str], Optional[str]]:
    """``settings.providers`` -> (limits, invalid_entries, global_error).

    ``limits`` maps provider id -> positive int cap. ``invalid_entries`` maps
    provider id -> human-readable config error; routing a task at such a
    provider is refused. ``global_error`` (non-mapping ``providers``) refuses
    every task that carries an explicit ``route``.
    """
    if providers is _UNSET:
        return {}, {}, None
    if not isinstance(providers, Mapping):
        return {}, {}, (f"providers must be an object mapping provider ids to "
                        f"{{'max_batch': int}} (got {type(providers).__name__})")
    limits: dict[str, int] = {}
    invalid: dict[str, str] = {}
    for key, entry in providers.items():
        if not isinstance(key, str) or not key.strip():
            invalid[str(key)] = "provider id must be a non-empty string"
            continue
        limit, error = _validate_max_batch(key, entry)
        if error:
            invalid[key] = error
        elif limit is not None:
            limits[key] = limit
    return limits, invalid, None


class DelegatorRouteProvider(DelegationProvider):
    """Per-task route override via ``tasks[].route`` (PROMPT.md v1.1)."""

    def __init__(self, providers_settings: Any = _UNSET) -> None:
        self._limits, self._invalid, self._global_error = parse_providers(providers_settings)
        if isinstance(providers_settings, Mapping) and providers_settings:
            from hermes_cli.runtime_provider import load_config
            self._limits, self._invalid = _canonical_settings(
                providers_settings, self._limits, self._invalid, load_config())
        for provider_id, reason in self._invalid.items():
            logger.warning("delegator-route: invalid settings entry for provider %r: %s", provider_id, reason)
        if self._global_error:
            logger.warning("delegator-route: invalid settings: %s", self._global_error)

    @property
    def name(self) -> str:
        return BACKEND_NAME

    @property
    def display_name(self) -> str:
        return "Delegator Route"

    @property
    def summary(self) -> str:
        return "Each delegate_task task may pick its own provider/model/effort via `route`."

    def provider_limits(self) -> dict[str, int]:
        """Parsed ``max_batch`` table (provider id -> positive int). PROMPT D10: the core
        Gateway governor consumes this in the concurrency phase; nothing enforces it here."""
        return dict(self._limits)

    def invalid_provider_settings(self) -> dict[str, str]:
        """Provider ids whose ``max_batch`` entry is a config error (routes there are refused)."""
        return dict(self._invalid)

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        return {
            "route": {
                "type": ["object", "null"],
                "description": (
                    "Optional per-task model route. Use a specific Hermes provider ID (not 'auto'), "
                    "model name and reasoning effort. Omit 'route' or pass null to use the delegation default route. "
                    "A non-null route that cannot be resolved as requested is refused."
                ),
                "properties": {
                    "provider": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Hermes provider id to run this task on.",
                    },
                    "model": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Model name available on that provider.",
                    },
                    "effort": {
                        "type": "string",
                        "enum": list(_EFFORT_CHOICES),
                        "description": "Reasoning effort for the child.",
                    },
                },
                "required": ["provider", "model", "effort"],
                "additionalProperties": False,
            }
        }

    def description(self, config: Mapping[str, Any]) -> str:
        return (
            "Each task may carry a `route` object {provider, model, effort} to override the "
            "child's model route for that task only. Use a specific Hermes provider ID; "
            f"'effort' is one of: {', '.join(_EFFORT_CHOICES)}. Omit `route` or pass null to use the "
            "delegation default route. A task with an invalid explicit `route` is refused during routing; "
            "its siblings can still run."
        )

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        route = task.get("route")
        if route is None:
            # Default route = the delegation section, same semantics as the bundled
            # default backend (service_tier stripped so an unknown key never becomes one).
            return {k: v for k, v in config.items() if k != "service_tier"}
        if not isinstance(route, Mapping):
            raise DelegationRouteError(
                "'route' must be an object {provider, model, effort} or be omitted entirely.")
        unknown = sorted(set(route) - _ROUTE_FIELDS)
        if unknown:
            raise DelegationRouteError(
                f"'route' takes only provider/model/effort; remove {unknown}.")
        missing = [name for name in ("provider", "model", "effort") if route.get(name) is None]
        if missing:
            raise DelegationRouteError(
                f"'route' is missing {missing}; provide provider, model and effort, or omit 'route'.")
        provider, model, effort = route["provider"], route["model"], route["effort"]
        if not isinstance(provider, str) or not provider.strip():
            raise DelegationRouteError("route.provider must be a non-empty Hermes provider id string.")
        if not isinstance(model, str) or not model.strip():
            raise DelegationRouteError("route.model must be a non-empty model name string.")
        if not isinstance(effort, str) or effort not in _EFFORT_CHOICES:
            raise DelegationRouteError(
                f"route.effort must be one of {', '.join(_EFFORT_CHOICES)} (got {effort!r}).")
        if self._global_error:
            raise DelegationRouteError(
                f"delegator-route settings are invalid: {self._global_error}. Fix {_SETTINGS_POINTER}.")
        from hermes_cli.runtime_provider import load_config
        identity, requested, expected_url = _provider_identity(provider, load_config())
        if identity in self._invalid:
            raise DelegationRouteError(
                f"Provider '{identity}' has an invalid settings entry: {self._invalid[identity]}. "
                f"Fix {_SETTINGS_POINTER} or remove the entry.")
        _check_runtime_identity(identity, requested, expected_url, model.strip())
        return {
            "provider": requested,
            "model": model.strip(),
            "reasoning_effort": effort,
            "label": f"{identity}/{model.strip()}",
        }


def register(ctx) -> None:
    providers = ctx.get_config("providers", _UNSET)
    if providers is _UNSET:
        # Per-key backfill convention: only a missing key is seeded; explicit
        # values (including an explicit empty dict) are never overwritten.
        try:
            ctx.set_config("providers", {})
        except Exception:
            logger.warning("delegator-route: cannot backfill settings.providers", exc_info=True)
        providers = {}
    ctx.register_delegation_provider(DelegatorRouteProvider(providers))
