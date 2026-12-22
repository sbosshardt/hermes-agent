"""Prepare a managed worker's effective route without activating its transport.

Only the managed worker hands this object to its constructor. It stays in the
worker process, never in bootstrap, the outbox, a result frame or diagnostics.
"""
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from agent.managed_route import require_worker_mode
from agent.route_mode import provider_model_requires_responses_api
from utils import base_url_host_matches, base_url_hostname, same_base_url_origin


@dataclass(frozen=True, slots=True, repr=False)
class PreparedWorkerRoute:
    provider: str
    requested_provider: str
    model: str
    base_url: str
    api_mode: str
    api_key: object = field(repr=False)
    fallback: bool = False
    default_headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    default_query: tuple[tuple[str, str], ...] = field(default=(), repr=False)


class _RouteDraft(SimpleNamespace):
    _provider_model_requires_responses_api = staticmethod(provider_model_requires_responses_api)

    def _is_direct_openai_url(self, url=None):
        return base_url_hostname(self.base_url if url is None else url) == 'api.openai.com'

    def _is_azure_openai_url(self, url=None):
        return base_url_host_matches(self.base_url if url is None else url, 'openai.azure.com')

    @property
    def _base_url_lower(self):
        return self.base_url.lower()

    @property
    def _base_url_hostname(self):
        return base_url_hostname(self.base_url)


def _draft(provider, model, url):
    from hermes_cli.providers import is_actual_route
    if is_actual_route(provider, url):
        from hermes_cli.auth import normalize_actual_base_url
        url = normalize_actual_base_url(url)
    return _RouteDraft(provider=provider, model=model, base_url=url)


def _finish(route, requested, key, *, fallback=False, headers=None, query=None):
    from hermes_cli.runtime_provider_backends import _is_external_process_provider
    if (not route.provider or not route.model or not route.base_url or route.provider == 'moa'
            or _is_external_process_provider(route.provider)
            or route.base_url.lower().startswith(('acp://', 'acp+tcp://', 'moa://'))
            or not (key or route.api_mode == 'bedrock_converse')):
        require_worker_mode(None)
    require_worker_mode(route.api_mode)
    return PreparedWorkerRoute(route.provider, requested, route.model, route.base_url,
                               route.api_mode, key, fallback, tuple((headers or {}).items()),
                               tuple((query or {}).items()))


def _prepare_primary(runtime, model, model_config):
    from agent.agent_init import _normalize_route_model, _resolve_api_mode
    # Do not let the initializer's defaults erase an unknown or restricted runtime wire.
    explicit_mode = runtime.get('api_mode')
    require_worker_mode(explicit_mode)
    provider = str(runtime.get('provider') or '').strip().lower()
    requested = str(runtime.get('requested_provider') or model_config.get('provider') or provider).strip().lower()
    route = _draft(provider, runtime.get('model') or model, str(runtime.get('base_url') or ''))
    if explicit_mode == 'chat_completions' and provider != 'custom' and not model_config.get('api_mode'):
        explicit_mode = None  # share the legacy constructor's model-aware upgrade
    _resolve_api_mode(route, explicit_mode, provider or None, route.base_url)
    _normalize_route_model(route, explicit_mode)
    headers = runtime.get('extra_headers')
    if provider == requested == 'custom' and not headers:
        from hermes_cli.config import get_custom_provider_extra_headers
        from hermes_cli.runtime_provider import load_config
        headers = get_custom_provider_extra_headers(route.base_url, config=load_config())
    return _finish(route, requested, runtime.get('api_key'), headers=headers)


def _prepare_fallback(entry):
    from agent.agent_init_fallback import init_fallback_mode
    from agent.auxiliary_client import _normalize_aux_provider, _normalize_resolved_model, _select_openrouter_route
    from hermes_cli.fallback_config import resolve_entry_api_key
    from hermes_cli.providers import is_actual_route
    from hermes_cli.runtime_provider import _parse_api_mode, load_config

    from agent import auxiliary_client as aux
    provider = str(entry['provider']).strip().lower()
    if provider in {'auto', 'main', 'moa'}:
        require_worker_mode(None)  # discovery/facade selection cannot be flattened to a single route
    canonical = _normalize_aux_provider(provider)
    raw_mode = entry.get('api_mode') or entry.get('transport')
    for selector in ('api_mode', 'transport'):
        if entry.get(selector) and _parse_api_mode(entry[selector]) is None:
            require_worker_mode(None)
    key = resolve_entry_api_key(entry)
    url = entry.get('base_url')
    req = aux._ResolveRequest(canonical, provider, entry['model'], False, True, url, key, None, None, False, None)
    if canonical not in aux._EXPLICIT_PROVIDER_BRANCHES or provider.removeprefix('custom:') in aux._LOCAL_SERVER_ALIASES:
        selected = aux._select_named_custom_route(req, authoritative=True)
        if selected is not None:
            base, key, model, declared_mode, headers = selected
            if not base:
                return None
            route = _draft(provider, model, base)
            # The raw named declaration has already passed the boundary. Never let
            # `_to_openai_base_url` erase the native `/anthropic` endpoint in the plan.
            route.api_mode = (_parse_api_mode(raw_mode) or declared_mode or
                              init_fallback_mode(route, entry, base))
            return _finish_http_fallback(route, key, headers)
    if canonical == 'custom' and url:
        config = load_config()
        base, key = aux._select_explicit_custom_route(req, config=config)
        if not base:
            return None
        model = _normalize_resolved_model(entry['model'], canonical)
        route = _draft(canonical, model, base)
        route.api_mode = init_fallback_mode(route, entry, url)
        if route.api_mode == 'anthropic_messages':
            route.base_url = url.strip().rstrip('/')
        from hermes_cli.config import get_custom_provider_extra_headers
        headers = {**(aux._endpoint_default_headers(base, canonical, user_headers=False) or {}),
                   **get_custom_provider_extra_headers(base, config=config)}
        return _finish_http_fallback(route, key, headers, requested=provider)
    if canonical == 'openai-codex':
        # Same raw-Codex arm as the legacy init ladder: a bound OAuth key/URL pair,
        # never the fallback entry's key applied to a different host.
        key, base = aux._resolve_codex_credential_and_base(entry['model'])
        if not key:
            return None
        model = _normalize_resolved_model(entry['model'], canonical)
        route = _draft(canonical, model, base)
        route.api_mode = init_fallback_mode(route, entry, base)
        if route.api_mode != 'codex_responses':
            require_worker_mode(None)
        return _finish_http_fallback(route, key, aux._codex_cloudflare_headers(key, base_url=base), requested=provider)
    if canonical == 'nous':
        from hermes_cli.providers import nous_api_mode
        selected = aux._select_nous_route()
        if selected is None:
            return None
        key, base = selected
        model = _normalize_resolved_model(entry['model'], canonical)
        route = _draft(canonical, model, base)
        route.api_mode = init_fallback_mode(route, entry, base, default_mode=nous_api_mode(model, config=load_config()))
        return _finish_http_fallback(route, key, requested=provider)
    if canonical != 'openrouter':
        # Do not run a factory to discover its wire or skip a contender we cannot classify.
        require_worker_mode(None)
    selected, model = _select_openrouter_route(key, entry['model'], url, authoritative=True)
    if selected is None:
        return None  # same free-only/credential skip as legacy _try_openrouter
    model = _normalize_resolved_model(entry['model'] or model, 'openrouter')
    route = _draft(provider, model, selected['base_url'])
    route.api_mode = init_fallback_mode(route, entry, route.base_url)
    require_worker_mode(route.api_mode)
    if route.api_mode == 'bedrock_converse':
        # Legacy OpenRouter uses the HTTP client, never the AWS credential chain.
        require_worker_mode(None)
    if is_actual_route(provider, route.base_url):
        route.api_mode = 'chat_completions'  # legacy OpenAI client endpoint rewrite
    return _finish_http_fallback(route, selected['api_key'], aux.build_or_headers())


def _finish_http_fallback(route, key, headers=None, *, requested=None):
    from agent.agent_runtime_helpers import _profile_for_base_url
    from agent.auxiliary_client import _extract_url_query_params, _to_openai_base_url
    from inspect import getattr_static
    from providers import get_provider_profile
    from providers.base import ProviderProfile
    from urllib.parse import urlsplit

    require_worker_mode(route.api_mode)
    try:
        url = urlsplit(route.base_url)
        valid = url.scheme in {'http', 'https'} and url.hostname and url.username is None
        _ = url.port
    except ValueError:
        valid = False
    if not valid or route.api_mode == 'bedrock_converse':
        require_worker_mode(None)
    # A profile's own factory can activate a different wire using an HTTP-looking URL.
    # Check the two lookups the main factory would use, without invoking a profile hook.
    query = None
    if route.api_mode != 'anthropic_messages':
        base, query = _extract_url_query_params(route.base_url)
        route.base_url = _to_openai_base_url(base)
    if 'bedrock-mantle.' in base_url_hostname(route.base_url):
        require_worker_mode(None)  # the SDK would add a different credential source
    profile = get_provider_profile(route.provider) or _profile_for_base_url(route.base_url)
    if profile is not None:
        for method in ('create_client', 'build_client_kwargs_extras'):
            if getattr_static(profile, method, None) is not getattr_static(ProviderProfile, method):
                require_worker_mode(None)
        if profile.api_mode:
            require_worker_mode(profile.api_mode)
    return _finish(route, requested or route.provider, key, fallback=True, headers=headers, query=query)


def _bind_model_headers(route, model_config):
    from agent.auxiliary_client import _apply_user_default_headers

    configured_base = str(model_config.get('base_url') or '')
    # A fallback never inherits unbound primary headers. If the selected primary
    # has no configured URL, its resolved destination owns its own model headers.
    if not ((not configured_base and not route.fallback) or same_base_url_origin(configured_base, route.base_url)):
        return route
    headers = _apply_user_default_headers(None, config={'model': model_config}) or {}
    if not headers:
        return route
    headers.update(route.default_headers)
    return replace(route, default_headers=tuple(headers.items()))


def prepare_worker_route(resolve_primary, model, model_config, fallback_chain):
    from hermes_cli.auth import AuthError
    try:
        runtime = resolve_primary()
    except AuthError:
        for entry in fallback_chain:
            if route := _prepare_fallback(entry):
                return _bind_model_headers(route, model_config)
        raise
    return _bind_model_headers(_prepare_primary(runtime, model, model_config), model_config)
