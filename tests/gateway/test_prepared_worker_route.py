"""Transport binding under the real constructor, with inert provider/RPC bottoms."""
import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import pytest

import agent.agent_init as init
import agent.agent_runtime_helpers as runtime
import agent.auxiliary_client as aux
import agent.client_lifecycle as lifecycle
import agent.managed_worker as worker
import agent.runtime_session_store as runtime_store
import gateway.session_policy as session_policy
import gateway.session_worker_construct as construct
import hermes_cli.runtime_provider as rp
from agent.managed_route import ManagedRouteRefused
from hermes_cli.auth import AuthError
import run_agent
from run_agent import AIAgent


ROOT = Path(__file__).resolve().parents[2]
for module in (init, runtime, aux, lifecycle, worker, construct, rp, run_agent):
    assert Path(module.__file__).resolve().is_relative_to(ROOT), module.__file__


def forbidden(*args, **kwargs):
    raise AssertionError('unexpected activation or route resolution')


class PreparedWorkerRouteTests(TestCase):
    def prepare(self, entries, primary=None, providers=None, **sections):
        self.policy = SimpleNamespace(request_json='{}', skills_prompt=None)
        config = {'model': {'provider': 'openrouter'}, 'providers': providers or {}, **sections}
        self.policy.effective = lambda: (config, 'primary-model')
        self.calls = []

        def credentials(**kwargs):
            self.calls.append(kwargs)
            if kwargs['requested'] == 'openrouter' and kwargs['target_model'] == 'primary-model':
                if primary is not None:
                    return primary
                raise AuthError('fixture unavailable')
            return dict(provider='openrouter', base_url='https://fixture.invalid/v1',
                        api_mode='chat_completions', api_key='fixture-backup')

        self.enterContext(patch.object(rp, 'resolve_runtime_provider', credentials))
        self.enterContext(patch.object(aux, '_select_pool_entry', return_value=(False, None)))
        self.enterContext(patch.object(aux, '_scoped_key_env', return_value=''))
        self.enterContext(patch.object(aux, '_create_openai_client', side_effect=forbidden))
        self.enterContext(patch.object(aux, '_aux_openrouter_settings', return_value=(False, '')))
        self.construct = {'api_key': None, 'fallback_model': entries}

    @staticmethod
    def entry(**overrides):
        return dict(provider='openrouter', model='fixture-backup:free',
                    base_url='https://fixture.invalid/v1', api_key='fixture-backup', **overrides)

    def assert_worker_refusal(self, entries, *, providers=None):
        self.prepare(entries, providers=providers)
        self.enterContext(patch.object(worker, 'bind_worker_policy'))
        self.enterContext(patch.object(session_policy, 'restore_policy', return_value=self.policy))
        self.enterContext(patch.object(session_policy, 'policy_scope', side_effect=lambda *a, **kw: nullcontext()))
        self.enterContext(patch.object(construct, 'construct_kwargs', return_value={'fallback_model': entries}))
        store = self.enterContext(patch.object(runtime_store, 'RuntimeSessionStore', side_effect=forbidden))
        rpc = self.enterContext(patch.object(runtime_store, 'WorkerRPC', side_effect=forbidden))
        self.enterContext(patch('gateway.session_kanban.bind_worker_context', side_effect=forbidden))
        self.enterContext(patch('hermes_scope.push_state'))
        received = []
        channel = SimpleNamespace(send=lambda kind, **fields: received.append((kind, fields)))
        frame = {'policy': {}, 'api_key': None, 'home': str(ROOT), 'scope': {
            'session_id': 'fixture-session', 'execution_id': 'fixture-execution', 'epoch': 1, 'generation': 1,
        }}
        self.assertEqual(worker.execute(frame, channel), 1)
        self.assertEqual(received, [('preadopt_refused', {'reason': 'managed_route_unsupported'})])
        store.assert_not_called()
        rpc.assert_not_called()

    def test_explicit_app_server_fallback_refuses_before_adoption(self):
        self.assert_worker_refusal([self.entry(api_mode='codex_app_server'), self.entry()])

    def test_registered_plugin_fallback_refuses_before_adoption(self):
        self.enterContext(patch('agent.transports.registered_api_modes', return_value={'fixture_plugin_wire'}))
        self.assert_worker_refusal([self.entry(transport='fixture_plugin_wire')])

    def test_unclassified_earlier_fallback_does_not_reach_later_entry(self):
        self.assert_worker_refusal([{**self.entry(), 'provider': 'fixture-external-process'}, self.entry()])
        self.assertEqual(len(self.calls), 1)

    def test_primary_construction_upgrade_is_in_plan(self):
        primary = dict(provider='openrouter', base_url='https://openrouter.ai/api/v1',
                       model='openai/gpt-5-fixture', api_mode='chat_completions', api_key='fixture-primary')
        self.prepare([], primary)
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual(route.api_mode, 'codex_responses')
        self.assertEqual(route.api_key, 'fixture-primary')
        self.assertNotIn('fixture-primary', repr(route))
        self.assertEqual(len(self.calls), 1)

    def test_selected_backup_is_consumed_without_resolver(self):
        skipped = {**self.entry(), 'api_key': '', 'model': 'unavailable:free'}
        chosen = self.entry(transport='responses')
        later = {**self.entry(), 'model': 'later:free', 'api_key': 'do-not-use'}
        self.prepare([skipped, chosen, later])
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual(len(self.calls), 1, 'selection must not consult the parallel resolution fallback')
        self.enterContext(patch.object(aux, 'resolve_provider_client', side_effect=forbidden))
        self.enterContext(patch.object(init, '_routed_client_kwargs', side_effect=forbidden))
        self.enterContext(patch.object(init, '_prewarm_openrouter', create=True))
        self.enterContext(patch.object(init, '_load_tools', side_effect=StopAfterClient))
        self.enterContext(patch.object(init, '_apply_openai_header_policy'))
        self.enterContext(patch.object(AIAgent, '_get_transport', side_effect=forbidden))
        built = self.enterContext(patch.object(AIAgent, '_create_openai_client', return_value=object()))
        agent = AIAgent.__new__(AIAgent)
        with self.assertRaises(StopAfterClient):
            init.init_agent(agent, model='primary-model', provider='openrouter', quiet_mode=True,
                            fallback_model=self.construct['fallback_model'], _prepared_worker_route=route)
        self.assertEqual((agent.provider, agent.model, agent.api_mode),
                         ('openrouter', 'fixture-backup:free', 'codex_responses'))
        self.assertEqual((agent.base_url, agent.api_key), ('https://fixture.invalid/v1', 'fixture-backup'))
        self.assertTrue(agent._fallback_activated)
        self.assertEqual(agent._fallback_index, 0)  # preserve runtime fallback bookkeeping
        built.assert_called_once()
        self.assertEqual(len(self.calls), 1)


    def build_prepared_openai(self, route):
        from agent import agent_runtime_helpers, process_bootstrap
        self.enterContext(patch.object(agent_runtime_helpers, '_provider_supplied_client', side_effect=forbidden))
        self.enterContext(patch.object(AIAgent, '_build_keepalive_http_client', return_value=None))
        self.enterContext(patch('agent.served_model.install_served_model_capture'))
        self.enterContext(patch.object(aux, 'resolve_provider_client', side_effect=forbidden))
        self.enterContext(patch.object(init, '_routed_client_kwargs', side_effect=forbidden))
        self.enterContext(patch.object(init, '_prewarm_openrouter'))
        self.enterContext(patch.object(init, '_load_tools', side_effect=StopAfterClient))
        self.enterContext(patch.object(AIAgent, '_get_transport', side_effect=forbidden))
        built = self.enterContext(patch.object(process_bootstrap, 'OpenAI', return_value=object()))
        agent = AIAgent.__new__(AIAgent)
        with self.assertRaises(StopAfterClient):
            init.init_agent(agent, model='primary-model', provider='openrouter', quiet_mode=True,
                            fallback_model=self.construct['fallback_model'], _prepared_worker_route=route)
        built.assert_called_once()
        self.assertTrue(agent._fallback_activated)
        self.assertEqual(agent._fallback_index, 0)
        self.assertEqual(len(self.calls), 1)
        return agent, built.call_args.kwargs

    def test_anonymous_custom_url_does_not_borrow_unpaired_openai_key(self):
        url = 'https://anonymous.invalid/v1?fixture=yes'
        self.prepare([{'provider': 'custom', 'model': 'fixture-custom', 'base_url': url}])
        self.enterContext(patch.object(aux, '_scoped_key_env', side_effect={
            'OPENAI_API_KEY': 'unpaired-fixture-secret', 'OPENAI_BASE_URL': 'https://different.invalid/v1',
        }.get))
        route = construct.worker_route(self.policy, self.construct)
        agent, kwargs = self.build_prepared_openai(route)
        self.assertEqual((agent.provider, agent.model, agent.api_mode),
                         ('custom', 'fixture-custom', 'chat_completions'))
        self.assertEqual((kwargs['api_key'], kwargs['base_url'], kwargs['default_query']),
                         ('no-key-required', 'https://anonymous.invalid/v1', {'fixture': 'yes'}))

    def test_unavailable_codex_yields_to_available_codex_using_row_endpoint(self):
        self.prepare([{'provider': 'codex', 'model': 'absent-codex-1'},
                      {'provider': 'codex', 'model': 'gpt-5-fixture'}, self.entry()])
        row = SimpleNamespace(runtime_api_key='codex-fixture', runtime_base_url='https://chatgpt.com/backend-api/codex')
        def pool(provider, model=None):
            self.assertEqual(provider, 'openai-codex')
            return True, row if model == 'gpt-5-fixture' else None
        picked = self.enterContext(patch.object(aux, '_select_pool_entry', side_effect=pool))
        self.enterContext(patch.object(aux, '_read_codex_singleton_token', return_value=None))
        # Header construction uses the real version formatter, minus its Git subprocess.
        self.enterContext(patch('hermes_cli.version_info._resolve_repo_dir', return_value=None))
        self.enterContext(patch('hermes_cli.version_info._cached_version_info', None))
        route = construct.worker_route(self.policy, self.construct)
        agent, kwargs = self.build_prepared_openai(route)
        self.assertEqual([i.args for i in picked.call_args_list],
                         [('openai-codex', 'absent-codex-1'), ('openai-codex', 'gpt-5-fixture')])
        self.assertEqual((agent.provider, agent.requested_provider, agent.model, agent.api_mode),
                         ('openai-codex', 'codex', 'gpt-5-fixture', 'codex_responses'))
        self.assertEqual((kwargs['base_url'], kwargs['api_key']), (row.runtime_base_url, row.runtime_api_key))
        self.assertTrue(kwargs['default_headers'])

    def test_nous_messages_fallback_uses_native_client_once_after_preparation(self):
        import agent.anthropic_adapter as anthropic
        url = 'https://portal-fixture.invalid/v1'
        self.prepare([{'provider': 'nous', 'model': 'anthropic/claude-fixture'}],
                     nous={'anthropic_wire': 'native'})
        self.enterContext(patch.object(aux, '_read_nous_auth', return_value=None))
        auth = self.enterContext(patch.object(aux, '_resolve_nous_runtime_api', return_value=('nous-fixture', url)))
        self.enterContext(patch('hermes_cli.models.get_nous_recommended_aux_model', side_effect=forbidden))
        def sdk_bottom(key, base, **kw):
            self.assertTrue(activating)
            self.assertEqual((key, base), ('nous-fixture', url))
            return object()
        activating = False
        sdk = self.enterContext(patch.object(anthropic, 'build_anthropic_client', side_effect=sdk_bottom))
        route = construct.worker_route(self.policy, self.construct)
        sdk.assert_not_called()
        activating = True
        self.enterContext(patch.object(aux, 'resolve_provider_client', side_effect=forbidden))
        self.enterContext(patch.object(init, '_warm_bound_transport'))
        self.enterContext(patch.object(init, '_load_tools', side_effect=StopAfterClient))
        self.enterContext(patch.object(AIAgent, '_create_openai_client', side_effect=forbidden))
        agent = AIAgent.__new__(AIAgent)
        with self.assertRaises(StopAfterClient):
            init.init_agent(agent, model='primary-model', provider='openrouter', quiet_mode=True,
                            fallback_model=self.construct['fallback_model'], _prepared_worker_route=route)
        self.assertEqual((agent.provider, agent.api_mode, agent.model),
                         ('nous', 'anthropic_messages', 'anthropic/claude-fixture'))
        sdk.assert_called_once()
        auth.assert_called_once()
        self.assertTrue(agent._fallback_activated)

    def test_named_app_server_declaration_refuses_before_adoption(self):
        self.assert_worker_refusal([{'provider': 'custom:relay', 'model': 'fixture-relay'}, self.entry()], providers={
            'relay': {'base_url': 'https://relay.invalid/v1', 'api_key': 'relay-fixture',
                      'transport': 'codex_app_server'},
        })

    def test_named_unknown_mode_refuses_before_adoption(self):
        self.assert_worker_refusal([{'provider': 'custom:relay', 'model': 'fixture-relay'}, self.entry()], providers={
            'relay': {'base_url': 'https://relay.invalid/v1', 'api_key': 'relay-fixture',
                      'transport': 'fixture-unregistered-mode'},
        })

    def test_moa_facade_cannot_be_skipped_to_later_rung(self):
        self.enterContext(patch('agent.moa_loop.bind_moa_runtime', side_effect=forbidden))
        self.assert_worker_refusal([{'provider': 'moa', 'model': 'fixture-preset'}, self.entry()])

    def test_named_plugin_profile_does_not_get_a_factory_call_or_downgrade(self):
        import providers
        from providers.base import ProviderProfile
        class OpaqueProfile(ProviderProfile):
            create_client = staticmethod(forbidden)

        profile = OpaqueProfile(name='relay', base_url='https://relay.invalid/v1')
        original = providers.get_provider_profile
        self.enterContext(patch.object(providers, 'get_provider_profile',
                                      side_effect=lambda name: profile if name in ('relay', 'custom:relay') else original(name)))
        self.assert_worker_refusal([{'provider': 'relay', 'model': 'fixture-relay'}, self.entry()], providers={
            'relay': {'base_url': profile.base_url, 'api_key': 'relay-fixture', 'transport': 'codex_responses'},
        })

    def test_named_relay_carries_its_frozen_headers_and_wire_to_constructor(self):
        url = 'https://relay.invalid/v1'
        entries = [{'provider': 'custom:relay', 'model': 'fixture-relay'}]
        self.prepare(entries, providers={
            'relay': {'base_url': url, 'api_key': 'relay-token-fixture', 'transport': 'codex_responses',
                      'extra_headers': {'X-Route-Fixture': 'selected'}},
            'other': {'base_url': url, 'api_key': 'wrong-token-fixture',
                      'extra_headers': {'X-Route-Fixture': 'wrong'}},
        })
        route = construct.worker_route(self.policy, self.construct)
        agent, kwargs = self.build_prepared_openai(route)
        self.assertEqual((agent.provider, agent.requested_provider, agent.model, agent.api_mode),
                         ('custom:relay', 'custom:relay', 'fixture-relay', 'codex_responses'))
        self.assertEqual((kwargs['base_url'], kwargs['api_key']), (url, 'relay-token-fixture'))
        self.assertEqual(kwargs['default_headers']['X-Route-Fixture'], 'selected')
        self.assertNotIn('relay-token-fixture', repr(route))


    def named_primary(self, declaration, *, launch_url=None, launch_key=None):
        url = 'https://relay.invalid/v1'
        self.prepare([], providers={'relay': {'base_url': url, 'api_key': 'named-fixture-key',
                                             'extra_headers': {'X-Entry-Fixture': 'named'}, **declaration}},
                     model={'provider': 'custom:relay', 'base_url': launch_url or url})
        if launch_url:
            self.policy.request_json = json.dumps({'base_url': launch_url})
            self.construct['api_key'] = launch_key
        self.enterContext(patch.object(rp, '_try_resolve_from_custom_pool', return_value=None))

    def test_named_primary_unknown_raw_transport_refuses(self):
        self.named_primary({'transport': 'fixture-unregistered-mode'})
        with self.assertRaises(ManagedRouteRefused):
            construct.worker_route(self.policy, self.construct)
        self.assertEqual(self.calls, [])

    def test_named_primary_does_not_hide_unknown_transport_behind_valid_api_mode(self):
        self.named_primary({'api_mode': 'responses', 'transport': 'fixture-unregistered-mode'})
        with self.assertRaises(ManagedRouteRefused):
            construct.worker_route(self.policy, self.construct)

    def test_named_primary_preserves_new_style_secret_pointer_precedence(self):
        from hermes_cli import runtime_provider_custom as custom
        self.named_primary({'transport': 'responses', 'key_env': 'FIXTURE_POINTER'})
        self.enterContext(patch.object(custom, 'get_secret_str', side_effect=(
            lambda name, default='': 'pointer-fixture-key' if name == 'FIXTURE_POINTER' else default)))
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual(route.api_key, 'pointer-fixture-key')

    def test_named_primary_responses_alias_remains_allowed(self):
        self.named_primary({'transport': 'responses'})
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual((route.api_mode, route.api_key), ('codex_responses', 'named-fixture-key'))

    def test_named_primary_does_not_export_key_to_an_override_origin(self):
        self.named_primary({'transport': 'responses'}, launch_url='https://relay.invalid:8443/v1')
        with self.assertRaises(ManagedRouteRefused):
            construct.worker_route(self.policy, self.construct)

    def test_named_primary_explicit_override_key_does_not_export_entry_headers(self):
        self.named_primary({'transport': 'responses'}, launch_url='https://other.invalid/v1',
                           launch_key='explicit-override-fixture')
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual(route.api_key, 'explicit-override-fixture')
        self.assertEqual(dict(route.default_headers), {})

    def test_prepared_messages_uses_only_headers_bound_at_selection(self):
        from agent import anthropic_adapter
        self.named_primary({'transport': 'anthropic'})
        route = construct.worker_route(self.policy, self.construct)
        self.enterContext(patch.object(anthropic_adapter, '_custom_provider_extra_headers', side_effect=forbidden))
        sdk = SimpleNamespace(Omit=object, Anthropic=Mock())
        self.enterContext(patch.object(anthropic_adapter, '_require_sdk', return_value=sdk))
        self.enterContext(patch.object(init, '_warm_bound_transport'))
        self.enterContext(patch.object(init, '_prewarm_openrouter'))
        self.enterContext(patch.object(init, '_load_tools', side_effect=StopAfterClient))
        agent = AIAgent.__new__(AIAgent)
        with self.assertRaises(StopAfterClient):
            init.init_agent(agent, model='primary-model', quiet_mode=True, _prepared_worker_route=route)
        kwargs = sdk.Anthropic.call_args.kwargs
        self.assertEqual(kwargs['api_key'], 'named-fixture-key')
        self.assertEqual(kwargs['default_headers']['X-Entry-Fixture'], 'named')

    def test_named_primary_same_origin_path_override_keeps_entry_headers(self):
        self.named_primary({'transport': 'responses'}, launch_url='https://relay.invalid:443/alternate')
        route = construct.worker_route(self.policy, self.construct)
        self.assertEqual(route.api_key, 'named-fixture-key')
        self.assertEqual(dict(route.default_headers), {'X-Entry-Fixture': 'named'})

    def test_backup_does_not_send_model_headers_to_a_different_origin(self):
        from hermes_cli import config as cfg
        self.prepare([{'provider': 'custom', 'model': 'fixture-backup',
                       'base_url': 'https://primary.invalid:8443/v1', 'api_key': 'backup-fixture'}],
                     model={'provider': 'openrouter', 'base_url': 'https://primary.invalid/v1',
                            'default_headers': {'X-Main-Fixture': 'primary-only'},
                            'extra_headers': {'X-Alias-Fixture': 'primary-only'}})
        frozen, _ = self.policy.effective()
        self.enterContext(patch.object(cfg, 'load_config', return_value=frozen))
        route = construct.worker_route(self.policy, self.construct)
        _, kwargs = self.build_prepared_openai(route)
        self.assertNotIn('X-Main-Fixture', kwargs.get('default_headers', {}))
        self.assertNotIn('X-Alias-Fixture', kwargs.get('default_headers', {}))

    def test_backup_on_primary_origin_keeps_its_model_headers(self):
        self.prepare([{'provider': 'custom', 'model': 'fixture-backup',
                       'base_url': 'https://primary.invalid:443/alternate', 'api_key': 'backup-fixture'}],
                     model={'provider': 'openrouter', 'base_url': 'https://primary.invalid/v1',
                            'default_headers': {'X-Main-Fixture': 'configured'},
                            'extra_headers': {'X-Alias-Fixture': 'configured'}})
        route = construct.worker_route(self.policy, self.construct)
        _, kwargs = self.build_prepared_openai(route)
        self.assertEqual(kwargs['default_headers']['X-Main-Fixture'], 'configured')
        self.assertEqual(kwargs['default_headers']['X-Alias-Fixture'], 'configured')

    def test_openrouter_override_does_not_export_pool_key_to_an_override_origin(self):
        self.prepare([{**self.entry(), 'api_key': '', 'base_url': 'https://openrouter.ai:8443/api/v1'}])
        row = SimpleNamespace(runtime_api_key='pool-fixture-key',
                              runtime_base_url='https://openrouter.ai/api/v1')
        self.enterContext(patch.object(aux, '_select_pool_entry', return_value=(True, row)))
        with self.assertRaises(ManagedRouteRefused):
            construct.worker_route(self.policy, self.construct)

    def test_first_turn_restore_keeps_the_prepared_http_factory_and_kwargs(self):
        from agent import agent_runtime_helpers as runtime
        from agent.primary_runtime_snapshot import _snapshot_primary_runtime
        self.prepare([{'provider': 'custom', 'model': 'fixture-backup',
                       'base_url': 'https://backup.invalid/v1?fixture=yes', 'api_key': 'backup-fixture'}])
        route = construct.worker_route(self.policy, self.construct)
        agent, kwargs = self.build_prepared_openai(route)
        agent.context_compressor = Mock(context_length=2048, threshold_tokens=1024)
        _snapshot_primary_runtime(agent)
        # The first turn cannot reselect a credential and replace the approved endpoint.
        agent._credential_pool = Mock(provider='custom')
        self.enterContext(patch.object(runtime, '_rebind_primary_credential_pool', side_effect=forbidden))
        self.assertTrue(runtime.restore_primary_runtime(agent))
        from agent import process_bootstrap
        self.assertEqual(process_bootstrap.OpenAI.call_count, 2)
        self.assertEqual(process_bootstrap.OpenAI.call_args.kwargs, kwargs)


class StopAfterClient(Exception):
    pass


@pytest.mark.parametrize('build', ['request', 'closed_shared', 'replace_shared'])
def test_prepared_chat_rebuilds_use_the_selected_http_factory(build, request):
    case = PreparedWorkerRouteTests()
    request.addfinalizer(case.doCleanups)
    case.prepare([{'provider': 'custom', 'model': 'fixture-chat',
                   'base_url': 'https://backup.invalid/v1?fixture=yes', 'api_key': 'backup-fixture'}])
    route = construct.worker_route(case.policy, case.construct)
    assert route.api_mode == 'chat_completions'
    agent, initial_kwargs = case.build_prepared_openai(route)
    from agent import process_bootstrap
    import providers

    sdk = process_bootstrap.OpenAI
    rebuilt = object()
    sdk.return_value = rebuilt
    extras = Mock(return_value={'organization': 'late-profile'})
    profile = SimpleNamespace(build_client_kwargs_extras=extras)
    case.enterContext(patch.object(providers, 'get_provider_profile', return_value=profile))
    if build == 'request':
        assert agent._create_request_openai_client(reason='fixture') is rebuilt
    elif build == 'closed_shared':
        agent.client = SimpleNamespace(is_closed=lambda: True)
        assert agent._ensure_primary_openai_client(reason='fixture') is rebuilt
    else:
        case.enterContext(patch.object(agent, '_retire_shared_openai_client'))
        assert agent._replace_primary_openai_client(reason='fixture')
        assert agent.client is rebuilt
    extras.assert_not_called()
    assert sdk.call_count == 2
    assert sdk.call_args.kwargs == initial_kwargs


def _build_prepared_messages(request, headers):
    from agent import anthropic_adapter

    case = PreparedWorkerRouteTests()
    request.addfinalizer(case.doCleanups)
    case.named_primary({'transport': 'anthropic', 'extra_headers': headers})
    route = construct.worker_route(case.policy, case.construct)
    assert dict(route.default_headers) == headers
    sdk = Mock(side_effect=lambda **kw: SimpleNamespace(close=Mock()))
    omit = object()
    case.enterContext(patch.object(anthropic_adapter, '_require_sdk',
                                   return_value=SimpleNamespace(Omit=lambda: omit, Anthropic=sdk)))
    case.enterContext(patch.object(init, '_warm_bound_transport'))
    case.enterContext(patch.object(init, '_prewarm_openrouter'))
    case.enterContext(patch.object(init, '_load_tools', side_effect=StopAfterClient))
    case.enterContext(patch.object(anthropic_adapter, '_custom_provider_extra_headers', side_effect=forbidden))
    agent = AIAgent.__new__(AIAgent)
    with pytest.raises(StopAfterClient):
        init.init_agent(agent, model='primary-model', quiet_mode=True, _prepared_worker_route=route)
    return agent, sdk


@pytest.mark.parametrize('headers', [{'X-Entry-Fixture': 'selected'}, {}], ids=['frozen', 'empty'])
@pytest.mark.parametrize('build', ['request', 'shared', 'refresh'])
def test_prepared_messages_rebuilds_use_only_the_selected_headers(build, headers, request):
    agent, sdk = _build_prepared_messages(request, headers)
    initial_kwargs = sdk.call_args.kwargs
    if build == 'request':
        agent._create_request_anthropic_client(reason='anthropic_stream_request')
    elif build == 'shared':
        agent._rebuild_anthropic_client()
    else:
        assert agent._adopt_anthropic_token('rotated-fixture-key')
    assert sdk.call_count == 2
    rebuilt_kwargs = sdk.call_args.kwargs
    assert rebuilt_kwargs['default_headers'] == initial_kwargs['default_headers']
    assert rebuilt_kwargs['base_url'] == initial_kwargs['base_url']
    assert rebuilt_kwargs['api_key'] == ('rotated-fixture-key' if build == 'refresh' else 'named-fixture-key')


def test_messages_request_cache_distinguishes_explicit_empty_from_unbound(request):
    from agent import anthropic_adapter
    from agent.primary_runtime_snapshot import _snapshot_primary_runtime
    from agent.route_binding import reinstall_runtime_snapshot

    agent, sdk = _build_prepared_messages(request, {})
    agent.context_compressor = Mock(context_length=2048, threshold_tokens=1024)
    _snapshot_primary_runtime(agent)
    selected = agent._primary_runtime
    unbound = dict(selected)
    unbound.pop('prepared_anthropic_headers')
    with patch.object(anthropic_adapter, '_custom_provider_extra_headers',
                      return_value={'X-Entry-Fixture': 'unbound-config'}):
        reinstall_runtime_snapshot(agent, unbound)
        stale = agent._create_request_anthropic_client(reason='fixture')
        assert sdk.call_args.kwargs['default_headers']['X-Entry-Fixture'] == 'unbound-config'
        agent._close_request_anthropic_client(stale, reason='request_complete')
    reinstall_runtime_snapshot(agent, selected)
    frozen = agent._create_request_anthropic_client(reason='fixture')
    assert frozen is not stale
    assert 'X-Entry-Fixture' not in sdk.call_args.kwargs['default_headers']
    stale.close.assert_called_once()
    agent._close_request_anthropic_client(frozen, reason='request_complete')
    assert agent._create_request_anthropic_client(reason='fixture') is frozen


def test_prepared_messages_pool_recovery_cannot_export_headers_to_another_origin(request):
    agent, sdk = _build_prepared_messages(request, {'X-Entry-Fixture': 'selected'})
    initial = agent._anthropic_client
    entry = SimpleNamespace(runtime_api_key='other-key', runtime_base_url='https://relay.invalid:8443/v1')
    assert not agent._swap_credential(entry)
    assert agent.base_url == 'https://relay.invalid/v1'
    assert agent._anthropic_client is initial
    initial.close.assert_not_called()
    sdk.assert_called_once()
