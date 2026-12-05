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
import re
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
_ROLE_MARKER = '[swarm-role:'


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
        return None, f"max_batch for provider '{provider_id}' must be a positive integer or 0 (got {type(value).__name__})"
    if value < 0:
        return None, f"max_batch for provider '{provider_id}' must not be negative"
    return (value or None), None


def _reject_ambiguous_name(name, config):
    """The host takes the first matching named entry; refuse if the spelling names two different entries."""
    from hermes_cli.config_providers import _normalize_custom_provider_entry, providers_dict_to_custom_providers
    from hermes_cli.providers import custom_provider_aliases

    spelling = name.replace(' ', '-')
    matches = []
    entries = providers_dict_to_custom_providers(config.get('providers'))
    legacy = config.get('custom_providers')
    if isinstance(legacy, list):
        # The compatibility view drops same-name, same-URL, same-model rows,
        # even when their credentials are different. Count before deduplication.
        entries += [_normalize_custom_provider_entry(entry) for entry in legacy]
    for entry in entries:
        if entry is None:
            continue
        label, key = entry.get('name', ''), entry.get('provider_key', '')
        if spelling in custom_provider_aliases(label, key):
            matches.append(entry)
    if len(matches) > 1:
        raise DelegationRouteError(f'Named provider {name!r} is ambiguous; choose a unique provider key or rename the conflicting entry.')


def _host_shortcut_identity(name, runtime):
    """These requested names are resolved before named endpoints in the host ladder."""
    if name in runtime._VERTEX_NAMES:
        return ('vertex', name, None)
    if name in ('moa', 'azure-foundry'):
        return (name, name, None)
    return None


def _reject_disabled_provider(config, *identities):
    from hermes_cli.config_providers import is_provider_enabled

    entries = config.get('providers')
    if isinstance(entries, dict):
        for name, entry in entries.items():
            if isinstance(name, str) and name.strip().lower() in identities and not is_provider_enabled(entry):
                raise DelegationRouteError('The requested provider is disabled in Hermes configuration; task not started.')


def _reject_malformed_named_address(name, config):
    from hermes_cli.config_providers import is_provider_enabled
    from hermes_cli.providers import custom_provider_aliases
    from hermes_cli.runtime_provider_custom import _entry_url, _shadowed_by_builtin, builtin_named_entries

    providers = config.get('providers')
    if not isinstance(providers, dict):
        return
    spelling = name.replace(' ', '-')
    if _shadowed_by_builtin(spelling):
        providers = builtin_named_entries(spelling, providers)
    for key, entry in providers.items():
        if not isinstance(entry, dict) or not is_provider_enabled(entry):
            continue
        if spelling in custom_provider_aliases(entry.get('name') or str(key), str(key)):
            if not isinstance(_entry_url(entry), str):
                raise DelegationRouteError('The named provider has an invalid endpoint type; expected an HTTP URL string.')


def _provider_identity(provider, config):
    """Return (canonical identity, resolver input, configured endpoint) without resolving credentials."""
    from hermes_cli import auth, runtime_provider as runtime
    from hermes_cli.config_providers import _normalize_custom_provider_entry, is_provider_enabled
    from hermes_cli.providers import custom_provider_slug
    from hermes_cli.runtime_provider_custom import _entry_url, named_custom_provider_config_path

    name = provider.strip().lower()
    if name == 'auto':
        raise DelegationRouteError("route.provider 'auto' does not identify a supplier; omit route for the default.")
    _reject_disabled_provider(config, name)
    shortcut = _host_shortcut_identity(name, runtime)
    if shortcut:
        _reject_disabled_provider(config, shortcut[0])
        return (shortcut)
    _reject_malformed_named_address(name, config)
    path = named_custom_provider_config_path(name, config)
    if path:
        _reject_ambiguous_name(name, config)
        section, key = path
        entry = config[section][key]
        identity = custom_provider_slug(entry.get('name', ''), key if section == 'providers' else entry.get('provider_key', ''))
        _reject_ambiguous_name(identity, config)
        if not is_provider_enabled(entry):
            raise DelegationRouteError('The requested named provider is disabled in Hermes configuration; task not started.')
        url = _entry_url(entry) if section == 'providers' else None
        if not url:
            # Legacy rows and camelCase-only endpoint entries use the host's compatibility view.
            normalized = _normalize_custom_provider_entry(entry, provider_key=key if section == 'providers' else '')
            url = normalized.get('base_url') if normalized else None
        if not isinstance(url, str) or not url.strip():
            raise DelegationRouteError(f'Named provider {name!r} has no usable endpoint.')
        return (identity, identity, url.strip())
    if name in runtime._LLAMACPP_ALIASES:
        _reject_disabled_provider(config, 'llamacpp')
        return ('llamacpp', name, None)
    expanded, endpoint = runtime.expand_direct_api_alias(name, None)
    if expanded != name and endpoint:
        return (name, name, endpoint)
    try:
        identity = auth.resolve_provider(name)
    except auth.AuthError as exc:
        raise DelegationRouteError(f'Unknown or unconfigured route.provider {name!r}; choose a Hermes provider ID.') from exc
    _reject_disabled_provider(config, identity)
    if identity in ('auto', 'custom'):
        raise DelegationRouteError(f'route.provider {name!r} needs a named endpoint; use custom:<name> or omit route.')
    return (identity, name, None)


def _matches_expected_url(requested, expected_url, resolved):
    """Account for the resolver's URL rewrites, keeping the comparison path-sensitive."""
    from hermes_cli.auth import normalize_actual_base_url
    from hermes_cli.models import normalize_opencode_base_url
    from hermes_cli.providers import is_actual_route
    from hermes_cli.route_identity import normalize_route_base_url
    from hermes_cli.runtime_provider_custom import _opencode_family_for_custom

    expected_url = expected_url.strip().rstrip('/')
    actual_url = normalize_route_base_url(resolved.get('base_url'))
    if is_actual_route(resolved.get('provider'), expected_url):
        expected_url = normalize_actual_base_url(expected_url)
    if actual_url == normalize_route_base_url(expected_url):
        return True  # pinned transport and the named pool path can keep the unchanged URL
    family = _opencode_family_for_custom(requested, expected_url)
    if family:
        normalized = normalize_opencode_base_url(family, resolved.get('api_mode'), expected_url)
        return (actual_url == normalize_route_base_url(normalized))
    return False


def _validate_runtime_identity(identity, requested, expected_url, resolved, *, endpoint_policy=None):
    """Compare the actual runtime with the route selected from configuration."""
    from utils import base_url_host_matches

    # This subprocess uses Codex's own provider configuration and authentication,
    # not the endpoint/key in the Hermes runtime bundle. Neither preflight can
    # attest to the actual route, even when the reported Hermes URL matches.
    if resolved.get('api_mode') == 'codex_app_server':
        raise DelegationRouteError(
            f'Explicit route {identity!r} uses codex_app_server, whose actual endpoint and credentials '
            'cannot be verified by Hermes; task not started. Choose a verifiable transport, or omit route '
            'only if the delegation default is acceptable.')

    actual = str(resolved.get('provider') or '').strip().lower()
    url = resolved.get('base_url')
    expected = 'custom' if expected_url or identity == 'llamacpp' else identity
    if actual != expected or (identity != 'openrouter' and not expected_url and base_url_host_matches(url or '', 'openrouter.ai')):
        raise DelegationRouteError(f'Explicit route {identity!r} resolved to a different provider ({actual or "unknown"}); task not started.')
    if expected_url and not _matches_expected_url(requested, expected_url, resolved):
        raise DelegationRouteError(f'Explicit route {identity!r} resolved to a different endpoint; task not started.')
    if not url and not (resolved.get('has_command') or resolved.get('command')) and identity not in ('vertex', 'bedrock'):
        raise DelegationRouteError(f'Explicit route {identity!r} has no endpoint; task not started.')
    if url and (expected_url or actual == 'custom' or str(url).lower().startswith(('http:', 'https:'))) and not _catalog_url(url):
        raise DelegationRouteError(f'Explicit route {identity!r} resolved to an invalid HTTP endpoint; task not started.')
    if url and endpoint_policy:
        # If Hermes has not detected a wire yet, its client may still use OpenAI's query handling.
        _reject_runtime_client_policy(endpoint_policy, identity, url,
                                      strip_query=resolved.get('api_mode') != 'anthropic_messages')


def _check_runtime_identity(identity, requested, expected_url, endpoint_policy, model):
    """Compatibility preflight for hosts without runtime_route_plan."""
    from hermes_cli import runtime_provider as runtime
    from hermes_cli.left_core_migration import installs_held
    from hermes_cli.runtime_provider_custom import LocalRuntimeUnavailableError

    try:
        with installs_held(), runtime.deferred_token_mint():
            resolved = runtime.resolve_runtime_provider(requested=requested, target_model=model)
    except Exception as exc:
        if isinstance(exc, LocalRuntimeUnavailableError) and exc.retryable:
            raise DelegationRouteError('The local model server may still be starting; try again in a moment.') from exc
        raise DelegationRouteError(f'Cannot resolve {identity!r}; check that its Hermes route and credentials are available.') from exc
    _validate_runtime_identity(identity, requested, expected_url, resolved, endpoint_policy=endpoint_policy)


def _canonical_settings(keys, limits, invalid, config):
    """Use the same identity for the limits and the errors, with no last-write-wins collision."""
    canonical_limits, canonical_invalid, seen = {}, {}, {}
    for key in keys:
        if not isinstance(key, str) or not key.strip():
            canonical_invalid[str(key)] = invalid[str(key)]
            continue
        try:
            identity, _, _ = _provider_identity(key, config)
        except (DelegationRouteError, KeyError, AttributeError, TypeError, ValueError) as exc:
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


def _valid_role_name(name):
    return (isinstance(name, str) and bool(name) and name[0].isalnum()
            and all(char.isalnum() or char in '_-' for char in name) and _catalog_id(name) == name)


def _read_role_settings(roles, default_role, selector):
    valid = {}
    if not isinstance(roles, Mapping):
        logger.warning('delegator-route: settings.roles must be an object; ignoring the role table')
        roles = {}
    for name, route in roles.items():
        if (not _valid_role_name(name) or not isinstance(route, Mapping) or route.keys() != _ROUTE_FIELDS
                or not _catalog_id(route.get('provider')) or not _catalog_id(route.get('model'))
                or route.get('effort') not in _EFFORT_CHOICES):
            logger.warning('delegator-route: ignoring invalid entry in settings.roles (expected a role name and provider/model/effort)')
            continue
        valid[name] = dict(route)
    if default_role != '' and (not isinstance(default_role, str) or default_role not in valid):
        logger.warning('delegator-route: settings.default_role does not name a valid role; ignoring the default role')
        default_role = ''
    if selector not in ('parameter', 'goal_prefix'):
        logger.warning('delegator-route: settings.role_selector must be parameter or goal_prefix; using parameter')
        selector = 'parameter'
    return (valid, default_role, selector)


def _marked_role(goal, selector):
    if not isinstance(goal, str):
        return (None)
    first, separator, body = goal.partition('\n')
    first = first.removesuffix('\r')
    # Only an obvious first-line marker candidate enters strict validation; Markdown prose stays inert.
    if not re.match(r'^\s*\[\s*swarm-role\s*(?:[:=：\]]|$)', first, re.IGNORECASE):
        return (None)
    if selector != 'goal_prefix':
        raise DelegationRouteError('The goal role marker requires goal_prefix mode; use worker_role instead.')
    if not first.startswith(_ROLE_MARKER) or not first.endswith(']') or not separator or not body.partition('\n')[0].strip():
        raise DelegationRouteError('Use [swarm-role:ROLE] on the first line and the task goal on the next line.')
    name = first[len(_ROLE_MARKER):-1]
    if not _valid_role_name(name):
        raise DelegationRouteError('The first-line swarm role marker has an invalid role name.')
    return (name)


def _task_model_route(task, roles, default_role, selector):
    name = _marked_role(task.get('goal'), selector)
    structured = task.get('worker_role')
    if structured is not None:
        if selector != 'parameter':
            raise DelegationRouteError('worker_role requires parameter mode; use the goal role marker instead.')
        name = structured
    if name is not None and (not isinstance(name, str) or name not in roles):
        choices = ', '.join(sorted(roles)) or '(none configured)'
        raise DelegationRouteError(f'Unknown worker role. Available roles: {choices}.')
    explicit = task.get('route')
    if explicit is not None:
        return (explicit)
    return (roles.get(name or default_role))


class DelegatorRouteProvider(DelegationProvider):
    """Per-task explicit or role-based model route (PROMPT.md v1.3)."""

    def __init__(self, providers_settings: Any = _UNSET, roles=_UNSET, default_role='', role_selector='parameter') -> None:
        self._limits, self._invalid, self._global_error = parse_providers(providers_settings)
        self._roles, self._default_role, self._role_selector = _read_role_settings(
            {} if roles is _UNSET else roles, default_role, role_selector)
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

    def _route_precedence(self):
        return ('Selection order: explicit route, then worker_role, then configured default_role, then the '
                'delegation default. Omitted or null route does not override a role.')

    def task_parameters(self, config: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
        params = {
            "route": {
                "type": ["object", "null"],
                "description": (
                    "Optional per-task model route. Use a specific Hermes provider ID (not 'auto'), "
                    "model name and reasoning effort. Omit 'route' or pass null to use the delegation default route. "
                    "A non-null route that cannot be resolved as requested is refused. "
                    'Example: {"provider":"custom","model":"...","effort":"low"}'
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
        if self._role_selector == 'parameter' and self._roles:
            params['route']['description'] = (
                'Optional per-task model route. Use a specific Hermes provider ID (not auto), model and reasoning effort. '
                + self._route_precedence() + ' An invalid explicit route or role is refused.'
            )
            params['worker_role'] = {
                'type': ['string', 'null'],
                'enum': [*sorted(self._roles), None],
                'description': 'Optional preset model route. A valid explicit route overrides a valid role. '
                               'Omit the role or pass null to leave it unspecified.',
            }
        return (params)

    def description(self, config: Mapping[str, Any]) -> str:
        description = (
            "Each task may carry a `route` object {provider, model, effort} to override the "
            "child's model route for that task only. Use a specific Hermes provider ID; "
            f"'effort' is one of: {', '.join(_EFFORT_CHOICES)}. Omit `route` or pass null to use the "
            "delegation default route. A task with an invalid explicit `route` is refused during routing; "
            "its siblings can still run. If you need an explicit route and do not know the provider "
            "or model ID, use `list_delegation_routes` if available. Do not guess IDs.\n"
            "Example: tasks:[{\"goal\":\"...\",\"context\":\"...\",\"route\":{\"provider\":\"custom\",\"model\":\"<model-id>\",\"effort\":\"low\"}}]\n"
            "Discovery: call list_delegation_routes with no arguments to list provider IDs; pass a provider "
            "ID to list its registered model IDs. Never guess provider or model IDs."
        )
        if self._role_selector == 'parameter' and self._roles:
            description = description.replace(
                'Omit `route` or pass null to use the delegation default route.', self._route_precedence())
            roles_list = ', '.join(sorted(self._roles))
            description += (
                f'\nRoles: worker_role selects a preset route. Current roles: {roles_list}. '
                'Precedence: explicit route > worker_role > default_role > Hermes delegation default.'
            )
        return (description)

    def route_task(self, task: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Any]:
        answer, expectation = self._route_and_expectation(task, config)
        if expectation is not None:
            _check_runtime_identity(*expectation, answer['model'])
        return (answer)

    def runtime_route_plan(self, task, config):
        """For hosts with the optional extension, validate their actual credential resolution."""
        from functools import partial
        from hashlib import sha256
        from json import dumps
        from agent import delegation_provider

        answer, expectation = self._route_and_expectation(task, config)
        if expectation is None:
            return (answer, None)
        # Endpoints may contain a credential in the URL. The cache discriminator need not contain it.
        identity = sha256(dumps(expectation, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()
        plan_type = getattr(delegation_provider, 'RuntimeRoutePlan', None)
        if plan_type is None:
            return (answer, None)
        provider, requested, endpoint, policy = expectation
        validate = partial(_validate_runtime_identity, provider, requested, endpoint, endpoint_policy=policy)
        return (answer, plan_type(identity, validate))

    def _route_and_expectation(self, task, config):
        route = _task_model_route(task, self._roles, self._default_role, self._role_selector)
        if route is None:
            # Default route = the delegation section, same semantics as the bundled
            # default backend (service_tier stripped so an unknown key never becomes one).
            return ({k: v for k, v in config.items() if k != "service_tier"}, None)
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
        runtime_config = load_config()
        identity, requested, expected_url = _provider_identity(provider, runtime_config)
        endpoint_policy = _client_endpoint_policy(runtime_config)
        if expected_url and identity.startswith('custom:'):
            if not _catalog_url(expected_url):
                raise DelegationRouteError(f'Named provider {identity!r} has no usable HTTP endpoint; task not started.')
            for url in sorted(_possible_named_endpoint_urls(identity, expected_url)):
                _reject_runtime_client_policy(endpoint_policy, identity, url)
        if identity in self._invalid:
            raise DelegationRouteError(
                f"Provider '{identity}' has an invalid settings entry: {self._invalid[identity]}. "
                f"Fix {_SETTINGS_POINTER} or remove the entry.")
        return ({
            "provider": requested,
            "model": model.strip(),
            "reasoning_effort": effort,
            "label": f"{identity}/{model.strip()}",
        }, (identity, requested, expected_url, endpoint_policy))


def _catalog_text(value):
    if isinstance(value, str):
        return (value.strip() or None)
    return (None)


def _catalog_id(value):
    from agent.redact import redact_credential_shapes

    value = _catalog_text(value)
    if (value and '${' not in value and '://' not in value and value.isprintable()
            and redact_credential_shapes(value, force=True, keep_phone_numbers=True) == value):
        return (value)
    return (None)


def _catalog_url(value):
    from urllib.parse import urlsplit

    candidate = _catalog_text(value)
    if not candidate or '${' in candidate or any(char.isspace() or not char.isprintable() for char in candidate):
        return (None)
    try:
        parsed = urlsplit(candidate)
        # urlsplit alone accepts non-numeric and out-of-range ports until .port is read.
        port = parsed.port
        if parsed.scheme in ('http', 'https') and parsed.hostname and port != 0:
            return (candidate.rstrip('/'))
    except ValueError:
        pass
    return (None)


def _client_endpoint_policy(config):
    """URL lookups used by the SDK: only owners and policy presence, never credentials or values."""
    from hermes_cli.config_providers import _coerce_ssl_verify, is_provider_enabled
    from hermes_cli.providers import custom_provider_slug
    from hermes_cli.route_identity import normalize_route_base_url

    providers = config.get('providers')
    legacy = config.get('custom_providers')
    rows = []
    if isinstance(providers, dict):
        rows.extend((key, entry, False) for key, entry in providers.items() if is_provider_enabled(entry))
    if isinstance(legacy, list):
        # The host's SDK compatibility view does not drop disabled legacy rows.
        rows.extend(('', entry, True) for entry in legacy)
    by_url = {}
    for key, entry, old_style in rows:
        if not isinstance(entry, dict):
            continue
        base = entry.get('base_url', entry.get('baseUrl'))
        compatible = next((url for field in (base, entry.get('url'), entry.get('api'))
                           if (url := _catalog_url(field))), None)
        direct = None if old_style else _catalog_url(entry.get('api') or entry.get('url') or entry.get('base_url'))
        owner = custom_provider_slug(entry.get('name', ''), key)
        urls = set()
        for url in (compatible, direct):
            if url:
                urls.update(_possible_named_endpoint_urls(owner, url))
        lookup_url = normalize_route_base_url(compatible)
        extra_headers = entry.get('extra_headers')
        headers = isinstance(extra_headers, dict) and any(value is not None for value in extra_headers.values())
        tls = _coerce_ssl_verify(entry.get('ssl_verify')) is not None or bool(_catalog_text(entry.get('ssl_ca_cert')))
        for url in urls:
            by_url.setdefault(url, []).append((owner, url == lookup_url and headers, url == lookup_url and tls))
    return ({url: entries for url, entries in by_url.items() if any(h or t for _, h, t in entries)})


def _runtime_client_policy_conflict(policy, identity, url, *, strip_query=False):
    from urllib.parse import urlsplit, urlunsplit
    from hermes_cli.route_identity import normalize_route_base_url

    urls = {normalize_route_base_url(url)}
    # OpenAI client initialization strips the query before looking up headers and TLS.
    if strip_query and '?' in url:
        parsed = urlsplit(url)
        urls.add(normalize_route_base_url(urlunsplit(parsed._replace(query=''))))
    for candidate in sorted(urls):
        entries = policy.get(candidate, ())
        if len(entries) > 1 or any(owner != identity for owner, _, _ in entries):
            if any(headers for _, headers, _ in entries):
                return ('custom request headers')
            if any(tls for _, _, tls in entries):
                return ('custom TLS settings')
    return (None)


def _reject_runtime_client_policy(policy, identity, url, *, strip_query=False):
    conflict = _runtime_client_policy_conflict(policy, identity, url, strip_query=strip_query)
    if conflict:
        raise DelegationRouteError(
            f'Explicit route uses a shared endpoint with {conflict}; Hermes can apply settings from '
            'another provider by URL. Use a separate endpoint or remove the conflicting settings. Task not started.')


def _possible_named_endpoint_urls(identity, url):
    from urllib.parse import urlsplit, urlunsplit
    from hermes_cli.auth import normalize_actual_base_url
    from hermes_cli.route_identity import normalize_route_base_url
    from utils import base_url_hostname

    # Pools can keep the original URL; other resolver branches can rewrite it by transport.
    urls = {url}
    # Named runtimes resolve to 'custom'; only the hosted Actual endpoint matches.
    # The host's general is_actual_route() can discover provider overlays.
    if base_url_hostname(url) == 'api.actual.inc':
        urls.add(normalize_actual_base_url(url))
    # The host's OpenCode helpers also discover provider aliases. For this
    # conservative overlap check, include the possible wire paths without discovery.
    if base_url_hostname(url) == 'opencode.ai':
        parsed = urlsplit(url)
        path = parsed.path.rstrip('/').removesuffix('/v1')
        paths = {path, path + '/v1'}
        if path in ('/zen', '/zen/go'):
            paths.update(('/zen', '/zen/v1', '/zen/go', '/zen/go/v1'))
        urls.update(urlunsplit(parsed._replace(path=value)) for value in paths)
    elif identity.removeprefix('custom:').startswith(('opencode-go', 'opencode-zen')):
        parsed = urlsplit(url)
        urls.add(urlunsplit(parsed._replace(path=parsed.path.rstrip('/').removesuffix('/v1'))))
    return ({normalize_route_base_url(value) for value in urls})


def _catalog_merge(base, overlay):
    merged = dict(base)
    for key, value in overlay.items():
        prior = merged.get(key)
        if isinstance(prior, dict) and isinstance(value, dict):
            merged[key] = _catalog_merge(prior, value)
        elif value is not None or not isinstance(prior, dict):
            merged[key] = value
    return (merged)


def _catalog_id_for_normalization(value):
    # Keep a malformed truthy value in its precedence slot, without letting the host
    # stringify it or fall through to a lower-priority ID. _catalog_id rejects NUL.
    if isinstance(value, str):
        return (value)
    if value:
        return ('\x00')
    return (None)


def _catalog_sections(doc):
    # Project only what this tool uses. In particular, strip unknown nested model keys
    # before calling the host's model canonicalizer (which would log those keys).
    from hermes_cli.config_model_section import _normalize_root_model_keys

    if doc is None:
        return ({})
    if not isinstance(doc, dict):
        raise ValueError('invalid catalog document')
    config = {key: doc[key] for key in ('providers', 'custom_providers', 'model', 'delegation', 'provider', 'base_url', 'api_base')
              if key in doc}
    model = config.get('model')
    if isinstance(model, dict):
        projected = {}
        for key, value in model.items():
            if key in ('model', 'default', 'name') and isinstance(value, dict):
                projected[key] = {k: _catalog_id_for_normalization(value[k])
                                  for k in ('model', 'default', 'provider') if k in value}
            elif key in ('model', 'default', 'name', 'provider'):
                projected[key] = _catalog_id_for_normalization(value)
            elif key in ('base_url', 'api_base'):
                projected[key] = value
        config['model'] = projected
    if 'provider' in config:
        config['provider'] = _catalog_id_for_normalization(config['provider'])
    config = _normalize_root_model_keys(config)
    if isinstance(config.get('model'), str):
        config['model'] = {'default': config['model']}
    return (config)


def _read_catalog_file(path):
    from hermes_cli.config_backend import FileBackend

    try:
        return (_catalog_sections(FileBackend.read_path(path)))
    except FileNotFoundError:
        return ({})


def _catalog_sources():
    from os import environ
    from agent.safe_worker_policy import _current_policy, worker_config_snapshot
    from hermes_cli.config_backend import BACKEND_ENV
    from hermes_cli.managed_scope import get_managed_dir
    from hermes_constants import get_hermes_home

    if environ.get(BACKEND_ENV, '').strip().lower() not in ('', 'file'):
        return (None, None)
    policy = _current_policy()
    if (policy is not None and policy.ignore_user_config) or environ.get('HERMES_IGNORE_USER_CONFIG') == '1':
        return ({}, None)
    config = _read_catalog_file(get_hermes_home() / 'config.yaml')
    managed = get_managed_dir()
    if managed is not None:
        config = _catalog_merge(config, _read_catalog_file(managed / 'config.yaml'))
    snapshot = worker_config_snapshot()
    return (config, _catalog_sections(snapshot) if snapshot is not None else None)


def _catalog_model_ids(entry):
    from hermes_cli.config_providers import _normalize_provider_models

    models, _ = _normalize_provider_models(entry.get('models'))
    default_model = _catalog_id(entry.get('default_model', entry.get('defaultModel'))) or _catalog_id(entry.get('model'))
    ids = {model for value in models if (model := _catalog_id(value))}
    if default_model:
        ids.add(default_model)
    return (ids, default_model)


def _catalog_provider_names():
    # These modules are already imported by Hermes at startup. A normal auth registry
    # lookup can discover plugins and reload config; use only the already-loaded name tables.
    from sys import modules
    from hermes_constants import get_hermes_home, hermes_home_key

    auth = modules.get('hermes_cli.auth')
    names = set(getattr(auth, 'BUILTIN_PROVIDER_IDS', ()))
    aliases = dict(getattr(auth, '_PROVIDER_ALIASES', {}))
    plugins = modules.get('providers')
    shared = getattr(plugins, '_REGISTRY', {})
    layer = getattr(plugins, '_HOME_LAYERS', {}).get(hermes_home_key(get_hermes_home()))
    names.update(shared)
    names.update(getattr(layer, 'registry', {}))
    for table in (getattr(plugins, '_ALIASES', {}), getattr(layer, 'aliases', {})):
        for alias, canonical in table.copy().items():
            aliases.setdefault(alias, canonical)
    return (names | {'openrouter', 'openai', 'moa', 'azure-foundry', 'vertex', 'llamacpp'}, aliases)


def _catalog_identity(value, named, disabled, names, aliases):
    from sys import modules

    name = _catalog_id(value)
    if not name or (name := name.lower()) in disabled or name in ('auto', 'custom'):
        return (None)
    runtime = modules.get('hermes_cli.runtime_provider')
    if name in ('moa', 'azure-foundry') or name in getattr(runtime, '_VERTEX_NAMES', ('vertex',)):
        return (name)
    if not name.startswith('custom:'):
        spelling = name.replace(' ', '-')
    else:
        spelling = name
    candidates = named.get(spelling, ())
    # A canonical built-in ignores display-name-only matches unless the same spelling is also
    # the modern config key. A matching malformed/ambiguous lane must not turn into a built-in.
    if name in names and name != 'openai':
        candidates = [row for row in candidates if row[2] == spelling]
    if candidates:
        if len(candidates) == 1:
            identity, entry, _ = candidates[0]
            if entry is not None and identity not in disabled and len(named[identity]) == 1:
                return (identity)
        return (None)
    if name in getattr(runtime, '_LLAMACPP_ALIASES', ('llamacpp', 'llama.cpp', 'llama-cpp')):
        canonical = 'llamacpp'
    else:
        canonical = aliases.get(name, name)
    if canonical not in names or canonical in disabled or canonical in ('auto', 'custom'):
        return (None)
    if canonical != name and _catalog_identity(canonical, named, disabled, names, {}) != canonical:
        return (name)
    return (canonical)


def _catalog_entries(config, names, aliases):
    from hermes_cli.config_providers import is_provider_enabled
    from hermes_cli.providers import custom_provider_aliases, custom_provider_slug

    providers = config.get('providers')
    providers = providers if isinstance(providers, dict) else {}
    legacy = config.get('custom_providers')
    legacy = legacy if isinstance(legacy, list) else []
    entries = {}
    named = {}
    disabled = set()
    plain = {}
    endpoint_policy = _client_endpoint_policy(config)
    for key, raw in providers.items():
        key = _catalog_id(key)
        if not key or not isinstance(raw, dict):
            continue
        if not is_provider_enabled(raw) or (isinstance(raw.get('enabled'), str) and '${' in raw['enabled']):
            disabled.add(key.lower())
            continue
        endpoint = raw.get('api') or raw.get('url') or raw.get('base_url') or raw.get('baseUrl')
        if endpoint is None or endpoint == '':
            plain[key] = raw
            continue
        label = _catalog_id(raw.get('name')) or ''
        identity = custom_provider_slug('', key)
        url = _catalog_url(endpoint)
        entry = {'base_url': url, 'models': raw.get('models'),
                 'default_model': raw.get('default_model') or raw.get('defaultModel'), 'model': raw.get('model')} if url else None
        row = (identity, entry, key.lower().replace(' ', '-'))
        for alias in custom_provider_aliases(label, key):
            named.setdefault(alias, []).append(row)
    for raw in legacy:
        if not isinstance(raw, dict):
            continue
        name = _catalog_id(raw.get('name'))
        if not name:
            continue
        # Inspect raw rows before compatibility dedup. The host keeps disabled legacy rows
        # when checking collisions, even though the catalog never offers them as routes.
        endpoint = raw.get('base_url') or raw.get('baseUrl') or raw.get('url') or raw.get('api')
        url = _catalog_url(endpoint)
        identity = custom_provider_slug(name)
        enabled = raw.get('enabled')
        entry = {'base_url': url, 'models': raw.get('models'),
                 'default_model': raw.get('model') or raw.get('default_model') or raw.get('defaultModel')}
        if not url or not is_provider_enabled(raw) or (isinstance(enabled, str) and '${' in enabled):
            entry = None
        row = (identity, entry, None)
        for alias in custom_provider_aliases(name):
            named.setdefault(alias, []).append(row)
    for name, candidates in named.items():
        if name.startswith('custom:') and len(candidates) == 1:
            identity, entry, _ = candidates[0]
            if (identity == name and entry is not None and name not in disabled
                    and not any(_runtime_client_policy_conflict(endpoint_policy, identity, url)
                                for url in _possible_named_endpoint_urls(identity, entry['base_url']))):
                entries[name] = entry
    for name, entry in plain.items():
        identity = _catalog_identity(name, named, disabled, names, aliases)
        if identity and not identity.startswith('custom:'):
            entries.setdefault(identity, {}).setdefault('registered', []).append(entry)
    return (entries, named, disabled)


def _catalog_projection(config, names, aliases):
    entries, named, disabled = _catalog_entries(config, names, aliases)
    main = config.get('model')
    main = main if isinstance(main, dict) else {}
    delegation = config.get('delegation')
    delegation = delegation if isinstance(delegation, dict) else {}
    main_model = _catalog_id(main.get('default'))
    delegation_model = _catalog_id(delegation.get('model'))
    hints = {}
    for fields, model in ((main, main_model), (delegation, delegation_model)):
        identity = _catalog_identity(fields.get('provider'), named, disabled, names, aliases)
        if not identity:
            continue
        entry = entries.get(identity)
        if identity.startswith('custom:') and entry is None:
            continue
        raw_override = fields.get('base_url')
        override = _catalog_url(raw_override)
        if raw_override and (not override or override != (entry or {}).get('base_url')):
            if fields is not main or identity != 'azure-foundry' or not override:
                continue
            # Foundry's explicit route takes its endpoint from model.base_url, not providers.
            entries.setdefault(identity, {})['base_url'] = override
        entries.setdefault(identity, {})
        if model:
            hints.setdefault(identity, set()).add(model)
    catalog = {}
    for identity, entry in entries.items():
        models = set(hints.get(identity, ()))
        defaults = set()
        for registered in entry.get('registered', [entry]):
            ids, default = _catalog_model_ids(registered)
            models.update(ids)
            if default:
                defaults.add(default)
        catalog[identity] = (entry.get('base_url'), models, next(iter(defaults)) if len(defaults) == 1 else None)
    default_route = {'provider': _catalog_id(delegation.get('provider')), 'model': delegation_model}
    return (catalog, default_route)


def _catalog_result(config, provider, snapshot):
    names, aliases = _catalog_provider_names()
    entries, default_route = _catalog_projection(config, names, aliases)
    if snapshot is not None:
        # Frozen worker config may contain expanded env values. It can only narrow the
        # literal file view, never supply a new ID or hint to the model.
        frozen, frozen_default = _catalog_projection(snapshot, names, aliases)
        entries = {identity: (endpoint, models & frozen[identity][1],
                              default if default == frozen[identity][2] else None)
                   for identity, (endpoint, models, default) in entries.items()
                   if identity in frozen and endpoint == frozen[identity][0]}
        default_route = {field: value if value == frozen_default[field] else None for field, value in default_route.items()}
    if provider is None:
        return ({'providers': sorted(entries), 'default_route': default_route})
    if provider not in entries:
        return ({'error': 'Provider is not in this profile catalog. Call list_delegation_routes without arguments for provider IDs.'})
    _, models, default_model = entries[provider]
    return ({'provider': provider, 'models': sorted(models), 'default_model': default_model})


def _list_delegation_routes(args):
    from json import dumps
    from os import environ

    # A hosted callback does not receive the caller's frozen config or profile provider registry.
    if environ.get('HERMES_PLUGIN_HOST_PROCESS') == '1':
        return (dumps({'error': 'This offline catalog requires an in-process plugin to check the active session configuration.'}))
    provider = None
    if 'provider' in args:
        provider = _catalog_id(args['provider'])
        if provider is None:
            return (dumps({'error': 'provider must be a non-empty provider ID.'}))
        provider = provider.lower()
    try:
        config, snapshot = _catalog_sources()
        if config is None:
            return (dumps({'error': 'This offline catalog requires a local file configuration backend.'}))
        return (dumps(_catalog_result(config, provider, snapshot), ensure_ascii=False))
    except Exception as exc:
        logger.debug('delegator-route: list_delegation_routes catalog read failed: %s', exc, exc_info=True)
        return (dumps({'error': 'Could not read the provider and model catalog for this profile.'}))


def _register_route_catalog(ctx):
    name = 'list_delegation_routes'
    ctx.register_tool(name=name, toolset=BACKEND_NAME, handler=_list_delegation_routes, schema={
        'name': name,
        'description': ('List model providers registered in this Hermes profile, or list the locally registered '
                        'model IDs for one provider. This is configuration only, not a check of credentials or availability.'),
        'parameters': {
            'type': 'object',
            'properties': {'provider': {'type': 'string', 'minLength': 1,
                                       'description': 'Omit to list providers. Pass a returned provider ID to list its models.'}},
            'additionalProperties': False,
        },
    })


def _setting_or_default(ctx, key, default):
    value = ctx.get_config(key, _UNSET)
    if value is _UNSET:
        # Per-key backfill convention: only a missing key is seeded; explicit
        # values (including an explicit empty dict) are never overwritten.
        try:
            ctx.set_config(key, default)
        except Exception:
            logger.warning('delegator-route: cannot backfill settings.%s', key)
        return (default)
    return (value)


def register(ctx) -> None:
    providers = _setting_or_default(ctx, 'providers', {})
    roles = _setting_or_default(ctx, 'roles', {})
    default_role = _setting_or_default(ctx, 'default_role', '')
    selector = _setting_or_default(ctx, 'role_selector', 'parameter')
    ctx.register_delegation_provider(DelegatorRouteProvider(providers, roles, default_role, selector))
    _register_route_catalog(ctx)
    # v1.4: /swarm command + two-layer enforcement. The host loads this directory
    # as a real package (plugins_loader.py: submodule_search_locations), so the
    # relative import works; the fallback covers non-package execution (tests).
    try:
        from .swarm import register_swarm
    except ImportError:
        import importlib.util
        from pathlib import Path
        _spec = importlib.util.spec_from_file_location('delegator_route_swarm', Path(__file__).parent / 'swarm.py')
        if _spec is None or _spec.loader is None:
            raise ImportError('Cannot create module spec for swarm.py')
        _swarm_mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_swarm_mod)
        register_swarm = _swarm_mod.register_swarm
    register_swarm(ctx)
